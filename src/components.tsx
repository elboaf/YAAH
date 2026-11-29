import { useEscClose } from './useEscClose'
import { Fragment, memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react'
import { useVoiceAnswer } from "./use-voice-answer"
import {
  listConversations,
  createConversation,
  getConversation,
  getMessages,
  getConfig,
  updateConfig,
  setActiveModel,
  getProviders,
  listAvailableModels,
  getResolvedContextWindow,
  type ProviderModels,
  streamAgentTurn,
  type AgentEvent,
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
  listMcpServers,
  addMcpServer,
  removeMcpServer,
  reloadMcpServers,
  checkMcpCommand,
  type McpServerInfo,
  listAgents,
  addAgent,
  updateAgent,
  updateAgentModelEffort,
  deleteAgent,
  runAgentNow,
  getAgentTape,
  setAgentRetry,
  addAgentInstruction,
  updateAgentInstruction,
  deleteAgentInstruction,
  type ScheduledAgent,
  type AgentPolicy,
  type AgentSayMode,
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
  discoverHosts,
  localInstanceInfo,
  listRemoteDeviceConversations,
  getRemoteDeviceMessages,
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
  streamRemoteTurn,
  getSandboxStatus,
  type SandboxStatus,
  listProcesses,
  stopProcess,
  type DetachedProcess,
  probeImageProvider,
  getLoraCatalog,
  getInterceptorStatus,
  installInterceptor,
  type InterceptorStatus,
  type InterceptorInstallResult,
} from './api'
import { isWindowsPlatform } from './update'
import { createDeltaBuffer } from './deltaBuffer'
import { normalizeAskOptions } from './askOptions'
import { buildMessages, convWorkspaceCache, lastAssistantId, resolveSendTarget, resolveSendTargetAsync, tapeQuestionAction, selectMessages, goalIterationCount, useAgent, useError, useStatus, type AccessMode, type ChatMessage, type Toast, type PendingApproval, type PendingPlanApproval, type PendingQuestion, type ToolCall, type SubAgentRun, type AgentStatus, type TodoItem } from './store'
import { useUpdateCheck } from './update'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import { useTts, splitSentences, liveProse, spokenLine, setKokoroShaping } from './speech'
import { AgentContextPerProvider, providerEntryModels } from './AgentContextPerProvider'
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
// Tauri invoke rejections are plain strings, not Errors — `(e as Error).message`
// would print "undefined" and hide the real (permission) cause.
function errorMessage(e: unknown): string {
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
  const t = transcript.trim().toLowerCase().replace(/[.!?,:;]+$/g, '').trim()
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
      .replace(/[^\p{L}\p{N}\s]/gu, '')
      .replace(/\s+/g, ' ')
  const normed = labels.map((l) => ({ raw: l, norm: norm(l) }))
  // 1. Exact (normalized) match.
  const exact = normed.find((x) => x.norm === t)
  if (exact) return exact.raw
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
    sendAnswer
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
/** Live approval card: a tool call blocked by the access-mode gate (ask
 *  mode). Approve executes it, Deny returns an error to the model; typed
 *  text denies with that text as guidance. Plan mode reuses this card with
 *  the plan-exit chip. Voice answers ride the same 'yaah-answer-ask' event
 *  (labels are option rows like any ask_user card). */
function ApprovalCard({ approval }: { approval: PendingApproval }) {
  const setPendingApproval = useAgent((s) => s.setPendingApproval)
  const { customOpen, setCustomOpen, custom, setCustom, submitting, err, respond } = useCardSubmit(approval.callId, () => {
    setPendingApproval((a) => (a && a.callId === approval.callId ? null : a))
  })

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

  const { customOpen, setCustomOpen, custom, setCustom, submitting, err, respond } = useCardSubmit(pending.callId, (answer) => {
    setPendingPlanApproval((p) => (p && p.callId === pending.callId ? null : p))
    if (answer !== 'approve') return
    // The backend already saved access_mode=full before unblocking the run;
    // mirror it into the store so the UI follows immediately. Approve-only
    // and success-only: a failed submit must not flip the mode (pre-#667
    // behavior, restored during review of #667).
    setAccessMode('full')
    window.dispatchEvent(new CustomEvent('yaah-access-mode-changed', { detail: { mode: 'full' } }))
  })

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

/** Icon + color identity per tool, so rows read at a glance. */
function toolGlyph(name: string): string {
  if (name === 'ask_user') return '?'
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
  return '⚙'
}

function toolGlyphColor(name: string): string {
  if (name === 'ask_user') return 'text-orange-400'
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
  useEffect(() => {
    const w = wrapRef.current?.clientWidth ?? 0
    const t = tapeRef.current?.scrollWidth ?? 0
    setOffset(tapeOffsetPx(w, t))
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
function oneLine(s: string): string {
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
  useEffect(() => {
    const align = rowRef.current?.querySelector('[data-tape-align]')
    if (align instanceof HTMLElement) setTapeWidth(align.offsetLeft + align.offsetWidth)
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

  // Generated/enlarged images (generate_image, upscale_image): the image
  // IS the message. Render it directly in the tape instead of behind the
  // [+] expander - the user should see the artwork the moment it lands,
  // not a collapsed tool row. Backend marks these results display:"inline";
  // the fallback name check covers generate_image results streamed before
  // the marker existed.
  const resultObjInline = tc.result && typeof tc.result === 'object' ? (tc.result as Record<string, unknown>) : null
  const inlineTool = tc.name === 'generate_image' || tc.name === 'upscale_image'
  if (inlineTool && resultObjInline && !resultObjInline.error) {
    const inlineRel = typeof resultObjInline.image === 'string' ? resultObjInline.image : ''
    const inlineRels = Array.isArray(resultObjInline.images) ? resultObjInline.images.filter((v): v is string => typeof v === 'string' && !!v) : []
    const inlineImages = inlineRel ? [inlineRel, ...inlineRels] : inlineRels
    if (inlineImages.length > 0) {
      const savedTo = typeof resultObjInline.saved_to === 'string' ? resultObjInline.saved_to : ''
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
                alt="generated image"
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

  // Rich rendering per tool (Q43)
  const body = (() => {
    if (tc.name === 'ask_user') {
      return <AskUserTrace tc={tc} />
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
  })()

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
    const updateOffset = () => setPreviewOffset(tapeOffsetPx(viewport.clientWidth, tape.scrollWidth))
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

function AgentPromptChip({ prompt }: { prompt: string }) {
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
          🤖 Agent prompt{firstLine ? ` · ${firstLine}` : ''}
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

function ExpandableAttachmentChip({
  a,
}: {
  a: { name: string; content?: string; path?: string; size: number }
}) {
  const [expanded, setExpanded] = useState(false)
  const [fetched, setFetched] = useState<string | null>(null)
  const [missed, setMissed] = useState(false)
  const workspace = useAgent((s) => s.workspace)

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
  const completedCount = todos?.filter((t) => t.status === 'completed').length ?? 0
  return (
    <div className="lg-card mb-2" role="status">
      <div className="lg-head">
        <span aria-hidden="true" className="lg-caret">◆</span>
        <span className="lg-title">goal</span>
        {iteration > 1 && (
          <span className="lg-sub text-sky-300/90">iteration {iteration}</span>
        )}
        {todos && todos.length > 0 && (
          <span className="lg-sub text-zinc-400">{completedCount}/{todos.length} done</span>
        )}
      </div>
      {/* #893: display-only summary — the verbatim objective stays in the
          store / message history / agent context; only the rendered text is
          shortened. #893 part 2: the model line (summary) wins when present;
          the deterministic cap is the pending + fallback state. */}
      <div className="px-1 pb-1 pt-1 text-xs leading-snug text-zinc-200">{summary ? summarizeObjective(summary) : summarizeObjective(objective)}</div>
      {todos && todos.length > 0 && (
        <ul className="px-1 pb-2 pt-1 space-y-0.5">
          {todos.map((t, i) => (
            <li key={i} className="flex items-start gap-2 text-[11px] leading-snug">
              <span className="mt-0.5 shrink-0" aria-hidden="true">
                {t.status === 'completed' ? '✓' : t.status === 'in_progress' ? '→' : '·'}
              </span>
              <span className={
                t.status === 'completed'
                  ? 'text-zinc-500 line-through'
                  : t.status === 'in_progress'
                    ? 'text-sky-300/90'
                    : 'text-zinc-300'
              }>
                {t.content}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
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
}: {
  objective: string
  /** #893 (part 2): the model-produced summary line (display-only; the
   *  verbatim objective is the source of truth). When absent — call in
   *  flight or model fallback — the deterministic 90-char cap renders. */
  summary?: string
  iteration: number
  todos: TodoItem[]
  onClose: () => void
}) {
  const completedCount = todos.filter((t) => t.status === 'completed').length
  return (
    <div
      className="fixed right-5 top-5 z-[60] w-[min(340px,90vw)] rounded-lg border border-zinc-800/50 bg-zinc-900/95 shadow-2xl flex flex-col max-h-[calc(100vh-7rem)] overflow-hidden"
      role="status"
      aria-label="Goal checklist"
    >
      <div className="flex shrink-0 items-center justify-between border-b border-zinc-800/50 px-3 py-2">
        <div className="flex shrink-0 items-center gap-2 overflow-hidden">
          <span aria-hidden="true" className="lg-caret">◆</span>
          <span className="lg-title">goal</span>
          {iteration > 1 && (
            <span className="lg-sub text-sky-300/90">iteration {iteration}</span>
          )}
          {todos.length > 0 && (
            <span className="lg-sub">{completedCount}/{todos.length} done</span>
          )}
        </div>
        <button
          onClick={onClose}
          aria-label="Dismiss goal checklist"
          title="Dismiss"
          className="text-zinc-600 hover:text-zinc-300"
        >
          ×
        </button>
      </div>
      {/* #893: display-only summary — the verbatim objective stays in the
          store / message history / agent context; only the rendered text is
          shortened. #893 part 2: the model line (summary) wins when present;
          the deterministic cap is the pending + fallback state. */}
      <div className="shrink-0 px-3 py-2 text-xs leading-snug text-zinc-200 overflow-x-auto whitespace-pre-wrap break-words">{summary ? summarizeObjective(summary) : summarizeObjective(objective)}</div>
      <ul className="shrink-0 flex-1 space-y-0.5 overflow-y-auto px-3 pb-3 pt-1">
        {todos.map((t, i) => (
          <li key={i} className="flex items-start gap-2 text-[11px] leading-snug">
            <span
              aria-hidden="true"
              className={`mt-0.5 shrink-0 ${
                t.status === 'completed' ? 'text-green-400'
                  : t.status === 'in_progress' ? 'text-sky-300/90'
                    : 'text-zinc-600'
              }`}
            >
              {t.status === 'completed' ? '✓' : t.status === 'in_progress' ? '→' : '·'}
            </span>
            <span
              className={`min-w-0 break-words ${
                t.status === 'completed'
                  ? 'text-zinc-500 line-through'
                  : t.status === 'in_progress'
                    ? 'text-sky-300/90'
                    : 'text-zinc-300'
              }`}
            >
              {t.content}
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** Issue #279: memoized — a streaming delta only ever mutates ONE message
 *  object in the store (appendTextDelta clones just the touched message), so
 *  untouched rows keep reference identity and memo skips their re-render.
 *  Without this every delta re-rendered (and re-parsed markdown for) the
 *  whole transcript, compounding with stream rate. `live` stays in the
 *  compare: it flips independently of msg identity. */
const MessageView = memo(function MessageView({ msg, live }: { msg: ChatMessage; live?: boolean }) {
  // Persisted failure markers (backend writes role='system' when a turn
  // dies): a slim machine line, not a fake agent message.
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
    return <AgentPromptChip prompt={msg.content} />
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
                      <ExpandableAttachmentChip key={i} a={a} />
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
                  className="rounded bg-indigo-900/60 px-1.5 py-0.5 font-mono text-[10px] text-indigo-200"
                >
                  ${name}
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
  const { workspace, previewPath, setPreviewPath } = useAgent()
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
 */
export function ImageLightbox() {
  const { lightboxSrc, setLightboxSrc } = useAgent()
  const [zoom, setZoom] = useState(0) // index into LIGHTBOX_ZOOMS; 0 = fit-to-screen
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const drag = useRef<{ sx: number; sy: number; ox: number; oy: number; maxX: number; maxY: number } | null>(null)

  // Any (re)open resets to fit — a stale zoom from a previous image must not
  // carry into the next one.
  useEffect(() => {
    setZoom(0)
    setPan({ x: 0, y: 0 })
  }, [lightboxSrc])

  // Back at fit there is no overflow, so a stale pan offset from a previous
  // zoom level would visibly re-apply on the next zoom-in. Zero it here —
  // covers both the − button reaching 1x and the + cycle wrapping.
  useEffect(() => {
    if (zoom === 0) setPan({ x: 0, y: 0 })
  }, [zoom])

  // Esc closes, matching PreviewModal and the dialog shells.
  useEscClose(!!lightboxSrc, () => setLightboxSrc(null))
  if (!lightboxSrc) return null
  const src = imageSrc(lightboxSrc)
  const zoomed = zoom > 0
  return (
    <div
      className="fixed inset-0 z-50 flex flex-col items-center justify-center overflow-hidden bg-black/90 p-6"
      onPointerDown={(e) => {
        if (e.target === e.currentTarget) setLightboxSrc(null)
        else e.stopPropagation()
      }}
    >
      <div className="absolute right-3 top-3 z-10 flex items-center gap-1 rounded   bg-zinc-900/90 px-1 py-0.5">
        <button
          title="Zoom in (at max, cycles back to fit)"
          className="rounded px-1.5 text-sm leading-6 text-zinc-300 hover:bg-zinc-800"
          onClick={() => setZoom((z) => (z + 1) % LIGHTBOX_ZOOMS.length)}
        >
          +
        </button>
        <span className="min-w-10 text-center font-mono text-[11px] text-zinc-400">
          {LIGHTBOX_ZOOMS[zoom]}x
        </span>
        <button
          title="Zoom out"
          className="rounded px-1.5 text-sm leading-6 text-zinc-300 hover:bg-zinc-800"
          onClick={() => setZoom((z) => (z > 0 ? z - 1 : z))}
        >
          −
        </button>
        <button
          title="Reset"
          className="ml-1 rounded px-1.5 font-mono text-[11px] leading-6 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
          onClick={() => {
            setZoom(0)
            setPan({ x: 0, y: 0 })
          }}
        >
          reset
        </button>
      </div>
      {/* The zoom viewport: a definite-size flex box (flex-1 + min-h-0 inside
          the fixed-height column) that the image overflows when zoomed. Pan
          clamping measures against THIS box, and the caption below stays put
          because the oversized image never joins the column layout. */}
      <div className="flex min-h-0 w-full flex-1 items-center justify-center">
        <img
          src={src}
          alt="full-size image"
          draggable={false}
          className={`max-h-full max-w-full select-none rounded ${zoomed ? 'max-w-none cursor-grab' : 'cursor-zoom-in'}`}
          style={
            zoomed
              ? { transform: `translate(${pan.x}px, ${pan.y}px) scale(${LIGHTBOX_ZOOMS[zoom]})` }
              : undefined
          }
          onPointerDown={(e) => {
            e.stopPropagation()
            if (!zoomed) {
              setZoom(1)
              return
            }
            // Pan range: how far the scaled image may translate before its
            // far edge meets the viewport edge (the flex centers it, so each
            // direction gets half the total overflow). translate() runs
            // POST-scale in screen pixels — its argument needs no /factor.
            const factor = LIGHTBOX_ZOOMS[zoom]
            const el = e.currentTarget
            const box = el.parentElement
            const overflow = (axis: 'clientWidth' | 'clientHeight') =>
              box ? Math.max(0, el[axis] * factor - box[axis]) / 2 : 0
            // Pointer capture keeps the drag tracking even when the cursor
            // outruns the image — no janky mid-pan tracking loss. Guarded:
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
            }
          }}
          onPointerMove={(e) => {
            const d = drag.current
            if (!d) return
            setPan({
              x: clampPan(d.ox + (e.clientX - d.sx), d.maxX),
              y: clampPan(d.oy + (e.clientY - d.sy), d.maxY),
            })
          }}
          onPointerUp={() => (drag.current = null)}
          onPointerCancel={() => (drag.current = null)}
        />
      </div>
      <p className="mt-2 shrink-0 text-center font-mono text-[10px] text-zinc-500">
        {zoomed ? 'drag to pan · esc to close' : 'click to zoom · esc to close'}
      </p>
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
function ConfirmDialog({
  title,
  body,
  confirmLabel = 'Delete',
  onConfirm,
  onCancel,
}: {
  title: string
  body: string
  confirmLabel?: string
  onConfirm: () => void
  onCancel: () => void
}) {
  return (
    <DialogShell onClose={onCancel}>
      <div className="p-4">
        <h2 className="mb-1 text-sm font-semibold text-zinc-100">{title}</h2>
        <p className="mb-4 break-words text-xs leading-relaxed text-zinc-400">{body}</p>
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
            className="rounded border border-red-700 px-3 py-1.5 text-xs text-red-300 hover:bg-red-950"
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
  const [revision, setRevision] = useState<string | null>(null)
  const [draftMessages, setDraftMessages] = useState<ChatMessage[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [syncMessage, setSyncMessage] = useState<string | null>(null)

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
    if (!leaseToken) return
    const timer = window.setInterval(() => {
      void renewRemoteDeviceLease(hostId, conversationId, leaseToken).catch((error) => {
        setLeaseToken(null)
        setEditing(false)
        setDraftMessages(null)
        setSyncMessage(`Edit lease lost: ${errorMessage(error)}`)
      })
    }, 45_000)
    return () => window.clearInterval(timer)
  }, [hostId, conversationId, leaseToken])

  const startEditing = async () => {
    setBusy(true)
    setSyncMessage(null)
    try {
      const snapshot: RemoteSnapshot = await getRemoteDeviceSnapshot(hostId, conversationId)
      const lease = await acquireRemoteDeviceLease(hostId, conversationId, snapshot.revision, `yaah-${Date.now()}`)
      setRevision(snapshot.revision)
      setLeaseToken(lease.lease_token)
      setDraftMessages(buildMessages(snapshot.messages).map((message) => scopeRemoteMedia(message, hostId)))
      setEditing(true)
    } catch (error) {
      setSyncMessage(`Could not acquire edit lease: ${errorMessage(error)}`)
    } finally { setBusy(false) }
  }

  const cancelEditing = async () => {
    const token = leaseToken
    setLeaseToken(null)
    setEditing(false)
    setDraftMessages(null)
    setRevision(null)
    if (token) await releaseRemoteDeviceLease(hostId, conversationId, token).catch(() => {})
  }

  const saveEditing = async () => {
    if (!leaseToken || !revision || !draftMessages) return
    setBusy(true)
    setSyncMessage(null)
    try {
      const commitId = crypto.randomUUID()
      const snapshot = await getRemoteDeviceSnapshot(hostId, conversationId)
      if (snapshot.revision !== revision) throw new Error('stale revision; refresh before editing')
      const stored = draftMessages.map((message) => ({
        id: Number(message.id), role: message.role, content: message.content,
        tool_calls: message.toolCalls?.map((call) => ({ id: call.id, type: 'function', function: { name: call.name, arguments: JSON.stringify(call.args ?? {}) } })) ?? null,
        tool_call_id: null, images: message.images ?? [], sub_agent_transcript: message.subAgent ?? null,
      }))
      const result = await commitRemoteDeviceSnapshot(hostId, conversationId, {
        lease_token: leaseToken, revision, commit_id: commitId,
        conversation: { ...snapshot.conversation, title }, messages: stored,
      })
      setTranscript(hostId, conversationId, draftMessages)
      setRevision(result.revision)
      setSyncMessage('Changes saved to device.')
      await releaseRemoteDeviceLease(hostId, conversationId, leaseToken).catch(() => {})
      setLeaseToken(null)
      setEditing(false)
      setDraftMessages(null)
    } catch (error) {
      setSyncMessage(`Changes remain pending locally. Retry sync when the device reconnects: ${errorMessage(error)}`)
      void syncPendingRemoteDeviceCommits(hostId, conversationId).catch(() => {})
    } finally { setBusy(false) }
  }

  const renderedMessages = draftMessages ?? messages
  // #844 (follow-up): the remote objective — the replayed transcript's first
  // user message (the durable root prompt). The local path reads the
  // authoritative session_goal from the store; the thin-client replay carries
  // no row-level session_goal, so the first user row stands in.
  const remoteObjective = (renderedMessages ?? []).find((m) => m.role === 'user')?.content ?? ''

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
        if (ev.name === 'ask_user') {
          const a = (ev.args ?? {}) as {
            question?: string
            options?: Array<{ label: string; description?: string }>
          }
          useAgent.getState().setPendingQuestion({
            callId: ev.call_id ?? '',
            question: a.question ?? '',
            // #564: normalize the model-owned payload (see askOptions.ts).
            options: normalizeAskOptions(a.options),
            convKey: remoteKey,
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
        if (ev.name === 'ask_user') {
          useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey && q.callId === (ev.call_id ?? '') ? null : q))
        }
      } else if (ev.type === 'error') {
        useAgent.getState().setStatus(remoteKey, 'error')
      }
      setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
    }
    // Issue #308 (CodeRabbit): distinguish a rejected send from a failed
    // stream. Once an event has been delivered the turn started; a later
    // rejection keeps its rows and signals error instead of rolling back.
    let turnStarted = false
    const onEvent = (ev: { type: string; text?: string; say?: string; name?: string; result?: unknown; args?: unknown }) => {
      turnStarted = true
      applyEvent(ev)
    }
    try {
      await streamRemoteTurn(
        hostId,
        conversationId,
        text,
        workspace ?? '',
        onEvent,
        ac.signal,
        () => {},
      )
      // Issue #308: through setStatus so the #25 finish signal can fire.
      if (useAgent.getState().statusByConv[remoteKey] !== 'error') {
        useAgent.getState().setStatus(remoteKey, 'idle')
      }
      // Persist the streamed rows into the viewer's own transcript cache.
      setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
    } catch (error) {
      if (turnStarted) {
        // The stream failed mid-turn: preserve what was streamed and mark the
        // row with an error signal instead of silently going idle.
        useAgent.getState().setStatus(remoteKey, 'error')
        // A question parked when the stream died can never be answered.
        useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey ? null : q))
        setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
        setSendNote(`Turn failed — ${errorMessage(error)}`)
      } else {
        // The turn never started (offline/409): roll the optimistic rows back
        // and restore the draft so nothing is lost.
        useAgent.setState((s) => {
          const remaining = (s.messagesByConv[remoteKey] ?? []).filter((m) => m.id !== userId && m.id !== asstId)
          return {
            messagesByConv: { ...s.messagesByConv, [remoteKey]: remaining },
            statusByConv: { ...s.statusByConv, [remoteKey]: 'idle' }, // abort path: no signal (the turn never started)
          }
        })
        setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
        setComposerText(text)
        setSendNote(`Message could not be sent — ${errorMessage(error)}`)
      }
    } finally {
      streamingRef.current = false
    }
  }
  return (
    <DialogShell onClose={editing ? () => void cancelEditing() : onClose} panelClassName="flex max-h-[85%] w-full max-w-3xl flex-col rounded-lg   bg-zinc-900 shadow-2xl" panelRole="dialog" panelLabel={`Remote transcript: ${title}`}>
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
          {((remoteTodos && remoteTodos.length > 0) || (remoteObjective && remoteObjective !== (renderedMessages.find((m) => m.role === 'user')?.content ?? ''))) && (
            <ObjectiveCard objective={remoteObjective} iteration={goalIterationCount(renderedMessages ?? [])} todos={remoteTodos} />
          )}
          {renderedMessages && renderedMessages.length > 0 && <div className="space-y-4">{renderedMessages.map((message, index) => editing ? <label key={message.id} className="block"><span className="mb-1 block font-mono text-[10px] text-zinc-500">{message.role}</span><textarea aria-label={`Edit ${message.role} message ${index + 1}`} className="min-h-20 w-full rounded   bg-zinc-950 p-2 text-sm text-zinc-200" value={message.content} onChange={(event) => setDraftMessages((current) => current?.map((item, itemIndex) => itemIndex === index ? { ...item, content: event.target.value } : item) ?? null)} /></label> : <MessageView key={message.id} msg={message}/> )}</div>}
        </div>
      {/* #308 follow-up: the remote ask_user card — answers route to the
          device turn answer endpoint so the blocked runner resumes. The
          transcript itself carries no duplicate annotation: one question
          surface (ledger redesign, 2026-11-05). */}
      {pendingRemoteQuestion && (
        <div className="border-t border-orange-800/60 px-4 pb-3 pt-3">
          <AskUserCard key={pendingRemoteQuestion.callId} pending={pendingRemoteQuestion} remote={{ hostId, conversationId }} />
        </div>
      )}
      {!editing && (
        <footer className="flex items-end gap-2 border-t border-zinc-800 px-4 py-2">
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
// ConversationRow: the sidebar's list is a testable seam.
export function ConversationList({
  addingDevice,
  setAddingDevice,
}: {
  addingDevice: boolean
  setAddingDevice: (value: boolean) => void
}) {
  const { conversationId, setConversationId, loadHistory, setWorkspace, newConversation, workspace } = useAgent()
  // Per-conversation run status: rows with an in-flight turn show a spinner
  // (issue #10). Reference-stable selector — only re-renders on status writes.
  const statusByConv = useAgent((s) => s.statusByConv)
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
      .then(() => refreshAgents())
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
  const [deleteTarget, setDeleteTarget] = useState<{ id: number; title: string } | null>(null)
  // Move chat (issue #8): the row being relocated — the picker dialog reads
  // the workspace registry and POSTs /move, then this list refreshes.
  const [moveTarget, setMoveTarget] = useState<{ id: number; title: string; workspace: string | null } | null>(null)
  const [removeWsTarget, setRemoveWsTarget] = useState<WorkspaceRow | null>(null)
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
      setConvs(rows)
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
    getMessages(c.id)
      .then((rows) => loadHistory(c.id, rows))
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

  const renderRow = (c: typeof convs[number], isAgent: boolean) => (
    <ConversationRow
      key={c.id}
      conv={c}
      active={c.id === conversationId}
      running={isRunning(String(c.id), c.id)}
      blocked={isBlocked(String(c.id))}
      finished={finishedByConv[String(c.id)] ?? null}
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
      onDelete={() => setDeleteTarget({ id: c.id, title: c.title })}
      onMove={
        isAgent
          ? undefined
          : () => setMoveTarget({ id: c.id, title: c.title, workspace: c.workspace ?? null })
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
          <div key={ws.path ?? 'default'} className="mb-3">
            {/* Workspace section: bold header, hairline top rule, chat count,
                remove menu. The name IS the toggle: click expands the group
                and starts a new chat there; click again collapses. The active
                workspace (the open conversation's workspace) carries the
                state marker — it survives collapse so a hidden active chat
                stays findable. */}
            <div className="  pt-2 first:border-t-0 first:pt-0">
            <div className="group flex items-center gap-0.5 rounded px-1 py-1 hover:bg-zinc-800/60">
              <button
                ref={(el) => {
                  if (el && ws.id !== -1 && !ws.owner_id) wsHeaderRefs.current.set(ws.id, el)
                  else wsHeaderRefs.current.delete(ws.id)
                }}
                onPointerDown={(e) => {
                  if (ws.id !== -1 && !ws.owner_id) beginWorkspaceDrag(e, ws.id)
                }}
                className={`min-w-0 flex-1 truncate text-left font-mono text-[11px] font-semibold uppercase tracking-wider ${
                  isActiveWs ? 'text-zinc-100' : 'text-zinc-400'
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
                <span className="min-w-0 truncate">
                  {ws.label}
                  {ws.path !== null && !ws.exists && (
                    <span className="ml-1 text-amber-500" title="Folder not found on disk">
                      ⚠
                    </span>
                  )}
                </span>
                <span
                  className="ml-1.5 shrink-0 font-mono text-[10px] tracking-normal text-zinc-600"
                  title={`${items.length} conversation${items.length === 1 ? '' : 's'} in this workspace`}
                >
                  {items.length}
                </span>
              </button>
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
          body={`"${deleteTarget.title}" and all its messages will be removed. This cannot be undone.`}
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
  isAgent,
  onAgentSettings,
  onToggleEnable,
  agentEnabled,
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
  /** A scheduled agent's pinned chat (issue #41) — silhouette badge. */
  isAgent?: boolean
  /** Open the agent settings dialogue (agent chats only). */
  onAgentSettings?: () => void
  /** Pause/resume the agent's schedule (agent chats only) — issue #81: same
   *  toggle the AgentsDialog row has, reachable without the full dialog. */
  onToggleEnable?: () => void
  /** Current enabled state, for the menu item's label (with onToggleEnable). */
  agentEnabled?: boolean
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
}) {
  const liveTitle = useAgent((s) => s.titleByConv[String(conv.id)])
  // Issue #127: the open menu must close on any pointerdown outside it (the
  // toggle button keeps its own toggle behavior, so it is exempt). Document-
  // level listener, added only while open, cleaned up on close/unmount.
  const menuRef = useRef<HTMLDivElement>(null)
  const toggleRef = useRef<HTMLButtonElement>(null)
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
  return (
    <div className="lg-row group relative flex items-center">
      <button
        className={`flex min-w-0 flex-1 items-center rounded px-2 py-1.5 text-left text-xs group-focus-within:bg-zinc-800/60 ${
          active ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-300 hover:bg-zinc-800/60'
        }`}
        onClick={onOpen}
        title={liveTitle ?? conv.title}
        aria-label={liveTitle ?? conv.title}
      >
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
        </span>
        <span
          className={`ml-1.5 shrink-0 font-mono text-[9px] ${active ? 'text-blue-200' : 'text-zinc-600'}`}
        >
          {relTime(conv.updated_at)}
        </span>
      </button>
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
      {/* value isn't in any group (provider down / removed): keep it visible+selectable */}
      {value !== '' && !Object.values(byProvider).some((pm) => pm.models.includes(modelId)) && (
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

/** #76 — render the effort levels advertised for the selected model. */
export function EffortOptions({ efforts = [] }: { efforts?: string[] }) {
  return (
    <>
      <option value="">Default</option>
      {efforts.map((effort) => (
        <option key={effort} value={effort}>
          {effort.charAt(0).toUpperCase() + effort.slice(1)}
        </option>
      ))}
    </>
  )
}

export function modelReasoningEfforts(
  byProvider: Record<string, ProviderModels>,
  model: string,
): string[] {
  const parsed = parseModelScope(model)
  const candidates = parsed.provider ? [parsed.provider] : Object.keys(byProvider)
  for (const provider of candidates) {
    const info = byProvider[provider]?.model_info?.find((entry) => entry.id === parsed.model)
    if (info) return info.reasoning_efforts
  }
  return []
}

export function modelSupportsReasoning(
  byProvider: Record<string, ProviderModels>,
  model: string,
): boolean {
  const parsed = parseModelScope(model)
  const candidates = parsed.provider ? [parsed.provider] : Object.keys(byProvider)
  return candidates.some((provider) =>
    byProvider[provider]?.model_info?.some((entry) => entry.id === parsed.model && entry.supports_reasoning),
  )
}

export const EFFORT_HINT = 'Effort options are shown only when advertised by the model provider.'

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
  const { newConversation, workspace, setWorkspace, refreshGlobals, setConversationId, loadHistory } = useAgent()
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
    getConversation(convId)
      .then((conv) => {
        setWorkspace(conv.workspace ?? '')
        setConversationId(convId)
        return getMessages(convId)
      })
      .then((rows) => loadHistory(convId, rows))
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

/** MCP tool servers (Settings panel section). Each registered server is a
 *  local program the backend launches; its tools appear to the model as
 *  mcp_<server>_<tool>. Registration is trust — no per-call confirmations. */
type TransportKind = 'stdio' | 'http' | 'sse'

/** MCP tool servers (Settings panel section). Add flow mirrors Claude
 * Code's `claude mcp add`: pick stdio|http, then name + command/args or
 * url. env/headers live behind a collapsed disclosure; legacy SSE is a
 * checkbox there. Presets dropped (user decision, #129 follow-up).
 * Registration is trust. */
function McpSection() {
  const [servers, setServers] = useState<McpServerInfo[]>([])
  const [kind, setKind] = useState<TransportKind | null>(null)
  const [name, setName] = useState('')
  const [command, setCommand] = useState('')
  const [url, setUrl] = useState('')
  const [args, setArgs] = useState('') // one arg per line
  const [env, setEnv] = useState('') // one KEY=value per line
  const [headers, setHeaders] = useState('') // one KEY=value per line
  const [sse, setSse] = useState(false)
  const [busy, setBusy] = useState(false)
  const [fieldErr, setFieldErr] = useState<Record<string, string>>({})
  const [expanded, setExpanded] = useState<string | null>(null)
  const [editing, setEditing] = useState<string | null>(null)
  const [cmdWarn, setCmdWarn] = useState<string | null>(null)
  const [more, setMore] = useState(false)

  const refresh = useCallback(async () => {
    try {
      setServers((await listMcpServers()).servers)
    } catch {
      /* transient backend hiccup — the poll retries */
    }
  }, [])

  // Poll whenever any server isn't settled: 'starting' needs the ticks,
  // but a 'failed' server also moves in the background (backoff sleep,
  // manual retry), so a status frozen at the last render would lie.
  useEffect(() => {
    void refresh()
    const t = setInterval(() => {
      setServers((cur) => {
        if (cur.some((s) => s.status !== 'connected')) void refresh()
        return cur
      })
    }, 1500)
    return () => clearInterval(t)
  }, [refresh])

  // "KEY=value" pairs, one per line (comma separated also accepted).
  // Malformed parts are COLLECTED, not silently dropped (issue #129).
  const parseKv = (
    text: string,
  ): { values: Record<string, string>; bad: string[] } => {
    const values: Record<string, string> = {}
    const bad: string[] = []
    for (const part of text.split(/[\n,]/)) {
      const p = part.trim()
      if (!p) continue
      const eq = p.indexOf('=')
      if (eq <= 0) bad.push(p)
      else if (!values[p.slice(0, eq).trim()]) values[p.slice(0, eq).trim()] = p.slice(eq + 1).trim()
    }
    return { values, bad }
  }

  const isRemote = kind === 'http' || kind === 'sse'

  const setErr = (field: string, msg: string | null) =>
    setFieldErr((prev) => {
      const next = { ...prev }
      if (msg) next[field] = msg
      else delete next[field]
      return next
    })

  // Pre-save command check (issue #129): non-blocking warning when the
  // command can't be found on PATH.
  useEffect(() => {
    if (isRemote || !command.trim() || editing) {
      setCmdWarn(null)
      return
    }
    let alive = true
    const t = setTimeout(() => {
      checkMcpCommand(command.trim())
        .then((r) => {
          if (alive)
            setCmdWarn(
              r.found
                ? null
                : `"${command.trim().split(/\s+/)[0]}" was not found on PATH — this server will fail to start unless it is installed or the path is absolute.`,
            )
        })
        .catch(() => {})
    }, 400)
    return () => {
      alive = false
      clearTimeout(t)
    }
  }, [command, isRemote, editing])

  const resetForm = () => {
    setName('')
    setCommand('')
    setUrl('')
    setArgs('')
    setEnv('')
    setHeaders('')
    setKind(null)
    setSse(false)
    setEditing(null)
    setMore(false)
    setFieldErr({})
  }

  const fillForm = (srv: McpServerInfo) => {
    const remote = srv.url !== ''
    setKind(remote ? (srv.transport === 'sse' ? 'sse' : 'http') : 'stdio')
    setCommand(remote ? '' : srv.command)
    setUrl(remote ? srv.url : '')
    setArgs(remote ? '' : srv.args.join('\n'))
    setEnv(Object.entries(srv.env ?? {}).map(([k, v]) => `${k}=${v}`).join('\n'))
    setHeaders(Object.entries(srv.headers ?? {}).map(([k, v]) => `${k}=${v}`).join('\n'))
    setSse(srv.transport === 'sse')
    // env/headers exist? open the disclosure so they're visible.
    setMore(
      remote ? Object.keys(srv.headers ?? {}).length > 0 : Object.keys(srv.env ?? {}).length > 0,
    )
  }

  const run = async (fn: () => Promise<void>) => {
    setBusy(true)
    try {
      await fn()
    } catch (e) {
      setErr('row', String((e as { message?: string }).message ?? e))
    } finally {
      setBusy(false)
    }
  }

  const submit = async (target?: string) => {
    const errs: Record<string, string> = {}
    const remote = kind === 'http' || kind === 'sse'
    if (!name.trim()) errs.name = 'name is required'
    else if (!/^[A-Za-z0-9_-]{1,40}$/.test(name.trim()))
      errs.name = 'letters, digits, - and _ only (max 40 chars)'
    if (remote) {
      if (!/^https?:\/\//.test(url.trim())) errs.url = 'a URL must start with http(s)://'
    } else {
      if (!command.trim()) errs.command = 'a command is required for a local server'
    }
    const envParsed = parseKv(env)
    if (envParsed.bad.length) errs.env = `malformed entries (need KEY=value): ${envParsed.bad.join(', ')}`
    if (remote) {
      const h = parseKv(headers)
      if (h.bad.length) errs.headers = `malformed entries (need KEY=value): ${h.bad.join(', ')}`
    }
    if (Object.keys(errs).length) {
      setFieldErr(errs)
      return
    }
    await run(async () => {
      const body = {
        name: name.trim(),
        ...(remote
          ? {
              url: url.trim(),
              headers: parseKv(headers).values,
              transport: kind === 'sse' ? 'sse' : '',
            }
          : { command: command.trim(), args: args.split('\n').map((l) => l.trim()).filter(Boolean) }),
        env: envParsed.values,
        ...(target ? { previous_name: target } : {}),
      }
      // Upsert: POST with a distinct `name` updates an existing entry —
      // that IS the edit path. previous_name renames when it changed.
      const saved = await addMcpServer(body)
      setServers(saved.servers)
      resetForm()
    })
  }

  const remove = async (server: string) => {
    await run(async () => {
      setServers((await removeMcpServer(server)).servers)
    })
  }

  const retryOne = async (server: string) => {
    await run(async () => {
      setServers((await reloadMcpServers(server)).servers)
    })
  }

  const toggleEdit = (srv: McpServerInfo) => {
    if (editing === srv.name) {
      resetForm()
      return
    }
    setEditing(srv.name)
    fillForm(srv)
  }

  const statusColor = (s: McpServerInfo['status']) =>
    s === 'connected'
      ? 'text-emerald-400'
      : s.startsWith('failed')
        ? 'text-red-400'
        : s === 'stopped'
          ? 'text-zinc-500'
          : 'text-amber-400'

  const textField = (
    value: string,
    onChange: (v: string) => void,
    placeholder: string,
    ariaLabel: string,
    type = 'text',
  ) => (
    <input
      className="w-full rounded bg-zinc-800 px-2 py-1 font-mono text-xs"
      value={value}
      type={type}
      onChange={(e) => onChange(e.target.value)}
      placeholder={placeholder}
      aria-label={ariaLabel}
    />
  )

  const fieldError = (key: string) =>
    fieldErr[key] ? <p className="mt-0.5 text-[10px] text-red-400">{fieldErr[key]}</p> : null

  const kvFields = (which: 'env' | 'headers') =>
    which === 'env' ? (
      <div>
        {textField(
          env,
          setEnv,
          'env: KEY=value (one per line)',
          'Server env',
          'password',
        )}
        <p className="mt-0.5 text-[10px] text-zinc-600">
          Use $&#123;env:VAR&#125; as the value to reference an environment variable without
          storing the secret.
        </p>
        {fieldError('env')}
      </div>
    ) : (
      <div>
        {textField(
          headers,
          setHeaders,
          'headers: Authorization=Bearer token (one per line)',
          'Server headers',
          'password',
        )}
        {fieldError('headers')}
      </div>
    )

  // The transport-specific fields shared by add and edit modes.
  const transportFields = (
    <>
      {isRemote ? (
        <>
          {textField(url, setUrl, 'https://example.com/mcp', 'Server URL')}
          {fieldError('url')}
        </>
      ) : (
        <>
          {textField(command, setCommand, 'npx -y @modelcontextprotocol/server-filesystem', 'Server command')}
          {fieldError('command')}
        </>
      )}
    </>
  )

  const advancedFields = (
    <div className="space-y-1">
      {isRemote && kvFields('headers')}
      {kind === 'stdio' && (
        <div>
          {textField(args, setArgs, 'args, one per line', 'Server args')}
          {fieldError('args')}
        </div>
      )}
      {kvFields('env')}
      {isRemote && (
        <label className="flex items-center gap-1.5 text-[10px] text-zinc-500">
          <input type="checkbox" checked={sse} onChange={(e) => setSse(e.target.checked)} />
          legacy SSE (try this if the connection fails)
        </label>
      )}
    </div>
  )

  return (
    <>
      <div className="mb-2 space-y-1.5">
        {servers.length === 0 && (
          <p className="text-[10px] text-zinc-600">
            No servers yet. Add a tool provider: a local command (stdio) or a remote URL (http).
          </p>
        )}
        {servers.map((s) => (
          <div key={s.name} className="rounded bg-zinc-900/60 p-2">
            <div className="flex items-center gap-2">
              <span className={`font-mono text-[10px] uppercase ${statusColor(s.status)}`}>
                {s.status}
              </span>
              <span className="font-mono text-xs text-zinc-200">{s.name}</span>
              <span className="flex-1 truncate font-mono text-[10px] text-zinc-600">
                {s.url
                  ? `${s.url}${s.transport === 'sse' ? ' (sse)' : ''}`
                  : `${s.command} ${s.args.join(' ')}`}
              </span>
              {s.protocol_version && (
                <span
                  className="shrink-0 font-mono text-[10px] text-zinc-600"
                  title="negotiated MCP protocol version"
                >
                  {s.protocol_version}
                </span>
              )}
              <button
                className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
                onClick={() => setExpanded(expanded === s.name ? null : s.name)}
              >
                {s.tools.length} tool{s.tools.length === 1 ? '' : 's'}
              </button>
              <button
                className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
                disabled={busy}
                onClick={() => void retryOne(s.name)}
                title="Restart this server and reset its failure budget"
              >
                retry
              </button>
              <button
                className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
                disabled={busy}
                onClick={() => toggleEdit(s)}
              >
                {editing === s.name ? 'cancel' : 'edit'}
              </button>
              <button
                className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-red-400 hover:bg-zinc-800"
                disabled={busy}
                onClick={() => void remove(s.name)}
              >
                remove
              </button>
            </div>
            {s.status.startsWith('failed') && s.error && (
              <p className="mt-1 text-[10px] text-red-400">{s.error}</p>
            )}
            {editing === s.name && (
              <div className="mt-1.5 space-y-1">
                {s.status.startsWith('failed') && s.error && (
                  <p className="text-[10px] text-red-400">
                    Last error: {s.error} — fix the fields below and Save.
                  </p>
                )}
                <input
                  className="w-full rounded bg-zinc-800 px-2 py-1 font-mono text-xs"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  aria-label={`Edit name for ${s.name}`}
                  placeholder="name"
                />
                {fieldError('name')}
                {transportFields}
                {more && advancedFields}
                <button
                  className="text-[10px] text-zinc-500 hover:bg-zinc-800 rounded px-1.5 py-0.5"
                  onClick={() => setMore((m) => !m)}
                >
                  {more ? '− env / args / headers' : '+ env / args / headers'}
                </button>
                <div className="flex justify-end gap-1.5">
                  <button
                    className="rounded px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
                    disabled={busy}
                    onClick={() => void submit(s.name)}
                  >
                    Save
                  </button>
                </div>
              </div>
            )}
            {expanded === s.name && (
              <ul className="mt-1.5 space-y-0.5">
                {s.tools.map((t) => (
                  <li key={t.name} className="text-[10px] text-zinc-400">
                    <span className="font-mono text-zinc-300">{t.name}</span>
                    {t.description ? ` — ${t.description}` : ''}
                  </li>
                ))}
                {s.tools.length === 0 && (
                  <li className="text-[10px] text-zinc-600">no tools discovered yet</li>
                )}
              </ul>
            )}
          </div>
        ))}

        {/* ---- add flow: stdio|http, then name + command/args or url ---- */}
        {!editing && (
          <div className="rounded bg-zinc-900/60 p-2">
            <div className="mb-1.5 flex gap-1.5">
              {(
                [
                  ['stdio', 'stdio'],
                  ['http', 'http'],
                ] as const
              ).map(([k, label]) => (
                <button
                  key={k}
                  className={`rounded px-2 py-1 text-xs ${kind === k || (k === 'http' && kind === 'sse') ? 'bg-zinc-700 text-zinc-100' : 'bg-zinc-800 text-zinc-400 hover:bg-zinc-800'}`}
                  onClick={() => {
                    setKind(k)
                    setSse(false)
                  }}
                >
                  {label}
                </button>
              ))}
              <span className="self-center text-[10px] text-zinc-600">
                {kind === null
                  ? 'pick a transport'
                  : isRemote
                    ? 'remote server over HTTP'
                    : 'local program'}
              </span>
            </div>
            {kind !== null && (
              <>
                <div className="flex gap-1.5">
                  <input
                    className="w-24 shrink-0 rounded bg-zinc-800 px-2 py-1 font-mono text-xs"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    placeholder="name"
                    aria-label="Server name"
                  />
                  {isRemote ? (
                    <input
                      className="min-w-0 flex-1 rounded bg-zinc-800 px-2 py-1 font-mono text-xs"
                      value={url}
                      onChange={(e) => setUrl(e.target.value)}
                      placeholder="https://example.com/mcp"
                      aria-label="Server URL"
                    />
                  ) : (
                    <input
                      className="min-w-0 flex-1 rounded bg-zinc-800 px-2 py-1 font-mono text-xs"
                      value={command}
                      onChange={(e) => setCommand(e.target.value)}
                      placeholder="npx -y @modelcontextprotocol/server-filesystem"
                      aria-label="Server command"
                    />
                  )}
                  <button
                    className="shrink-0 rounded px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
                    disabled={busy}
                    onClick={() => void submit()}
                  >
                    Add
                  </button>
                </div>
                {fieldError('name') ?? fieldError('url') ?? fieldError('command')}
                {cmdWarn && <p className="mt-1 text-[10px] text-amber-400">{cmdWarn}</p>}
                {more && <div className="mt-1.5">{advancedFields}</div>}
                <button
                  className="mt-1 text-[10px] text-zinc-500 hover:bg-zinc-800 rounded px-1.5 py-0.5"
                  onClick={() => setMore((m) => !m)}
                >
                  {more ? '− env / args / headers' : '+ env / args / headers'}
                </button>
              </>
            )}
          </div>
        )}
        <p className="text-[10px] text-zinc-600">
          Runs with your permissions — a server's tools appear to the agent as
          mcp_&lt;name&gt;_&lt;tool&gt;.
        </p>
      </div>
      {fieldErr.row && <p className="mb-2 text-xs text-red-400">{fieldErr.row}</p>}
    </>
  )
}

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

const agentInputCls =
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
  const [policy, setPolicy] = useState<AgentPolicy>(agent?.approval_policy ?? 'sandbox-only')
  // #296: when a fire's spoken briefing gets spoken (default arrival).
  const [sayMode, setSayMode] = useState<AgentSayMode>(agent?.say_mode ?? 'arrival')
  const [model, setModel] = useState(agent?.model ?? '')
  const [effort, setEffort] = useState(agent?.effort ?? '')
  const [memory, setMemory] = useState(agent?.memory_enabled ?? true)
  const [allowAsk, setAllowAsk] = useState(agent?.allow_ask_user ?? false)
  const [retention, setRetention] = useState(String(agent?.retention ?? 0))
  const [notify, setNotify] = useState(agent?.notify_on_success ?? false)
  const [enabled, setEnabled] = useState(agent?.enabled ?? true)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // Model list across every configured provider, grouped per provider for the
  // same provider-grouped select the sidebar footer uses. A per-agent override
  // may be a bare id (= active provider, unchanged behavior) or
  // "provider::model" to route the run at a specific provider — the backend
  // resolves both (model_client.chat swaps base/key/model as needed).
  const [byProvider, setByProvider] = useState<Record<string, ProviderModels>>({})
  const refreshAgents = useAgent((s) => s.refreshAgents)

  useEffect(() => {
    let alive = true
    listAvailableModels()
      .then((r) => {
        if (!alive) return
        setByProvider(r.providers)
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
        approval_policy: policy,
        say_mode: sayMode,
        model: model.trim(),
        effort,
        // #383: the editor form has no sub-agent field yet — an edit
        // preserves the agent's stored scope (AgentBody requires it).
        subagent_model: agent?.subagent_model ?? '',
        memory_enabled: memory,
        allow_ask_user: allowAsk,
        retention: Math.max(0, parseInt(retention, 10) || 0),
        notify_on_success: notify,
        enabled,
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
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Approval policy</span>
          <select className={agentInputCls} value={policy} onChange={(e) => setPolicy(e.target.value as AgentPolicy)}>
            <option value="sandbox-only">sandbox-only</option>
            <option value="autonomous">autonomous</option>
          </select>
        </label>
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Voice</span>
          <select
            className={agentInputCls}
            value={sayMode}
            onChange={(e) => setSayMode(e.target.value as AgentSayMode)}
          >
            <option value="arrival">arrival — speak when fired</option>
            <option value="visible">visible — speak when opened</option>
          </select>
        </label>
      </div>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        {policy === 'sandbox-only'
          ? 'Sandbox-only (default): tools that would need approval are skipped ("skipped: approval required") and the run continues — safe unattended.'
          : 'Autonomous (opt-in): everything auto-approves, including shell commands and file edits — only for agents you trust.'}
      </p>
      <label className="flex items-center gap-1.5">
        <input
          type="checkbox"
          checked={allowAsk}
          onChange={(e) => setAllowAsk(e.target.checked)}
        />
        <span
          className="text-[10px] text-zinc-400"
          title="Leave off for unattended agents: questions are then skipped with a note and the run continues."
        >
          May ask questions — the agent may pause to ask you something and waits for your answer.
        </span>
      </label>
      <div className="flex flex-wrap items-end gap-2">
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Model</span>
          <select
            className={agentInputCls}
            value={model}
            onChange={(e) => setModel(e.target.value)}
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
          <select className={agentInputCls} value={effort} onChange={(e) => setEffort(e.target.value)}>
            <option value="">default</option>
            <option value="low">low</option>
            <option value="medium">medium</option>
            <option value="high">high</option>
          </select>
        </label>
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Retention (runs, 0 = all)</span>
          <input className={`w-24 ${agentInputCls}`} value={retention} onChange={(e) => setRetention(e.target.value)} />
        </label>
      </div>
      <div className="flex flex-wrap gap-4 text-[11px] text-zinc-400">
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={memory} onChange={(e) => setMemory(e.target.checked)} />
          Memory — include transcript history in each fire
        </label>
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={notify} onChange={(e) => setNotify(e.target.checked)} />
          Notify on completion
        </label>
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
          Enabled
        </label>
      </div>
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
function AgentsDialog({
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
      await runAgentNow(a.id, { oneShot: a.enabled === false })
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
      await updateAgentModelEffort(a.id, value, a.effort)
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
                      {a.schedule_text} · {a.approval_policy} · <span title={a.model || 'default (inherit active model)'}>{rowModelLabel(a)}</span>
                      {a.next_fire_at && a.enabled ? ` · next ${relTime(a.next_fire_at)}` : ''}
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
    approval_policy: a.approval_policy,
    say_mode: a.say_mode,
    model: a.model,
    effort: a.effort,
    subagent_model: a.subagent_model,
    memory_enabled: a.memory_enabled,
    allow_ask_user: a.allow_ask_user,
    retention: a.retention,
    notify_on_success: a.notify_on_success,
    enabled,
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
 *  always; success only for agents with notify-on-success. */
function ToastCard({ toast }: { toast: Toast }) {
  const dismiss = useAgent((s) => s.dismissToast)
  useEffect(() => {
    const t = window.setTimeout(() => dismiss(toast.id), 6000)
    return () => window.clearTimeout(t)
  }, [toast.id, dismiss])
  const tone =
    toast.kind === 'error'
      ? 'border-red-800 bg-red-950/90 text-red-200'
      : toast.kind === 'success'
        ? 'border-emerald-800 bg-emerald-950/90 text-emerald-200'
        : ' bg-zinc-800/95 text-zinc-200'
  return (
    <div className={`pointer-events-auto rounded   px-3 py-2 shadow-lg ${tone}`}>
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <p className="text-xs font-medium">{toast.title}</p>
          {toast.body && <p className="mt-0.5 text-[10px] opacity-80">{toast.body}</p>}
        </div>
        <button className="shrink-0 opacity-60 hover:opacity-100" onClick={() => dismiss(toast.id)} aria-label="Dismiss">
          ✕
        </button>
      </div>
    </div>
  )
}

export function ToastStack() {
  const toasts = useAgent((s) => s.toasts)
  if (toasts.length === 0) return null
  return (
    <div className="pointer-events-none fixed bottom-4 right-4 z-[60] flex w-80 flex-col gap-2">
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
        } else if (a.notify_on_success) {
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

/**
 * Live follow for agent chats: a scheduled run streams inside the backend —
 * nothing pushes its events to the frontend — so the open chat only updates
 * by reloading history. While the pinned agent of the on-screen chat is
 * mid-run, re-pull the transcript at a fast clip and drain the backend's
 * tape buffer into the live telemetry tape (getAgentTape resumes by offset,
 * so only new events flow). One final pull of each when the run ends, so
 * the closing summary isn't cut off by the interval boundary. loadHistory
 * skips the reload while a user-started run owns the buffer.
 */
export function AgentChatLiveFollow() {
  const conversationId = useAgent((s) => s.conversationId)
  const agents = useAgent((s) => s.agents)
  const running =
    conversationId !== null &&
    agents.some((a) => a.running && a.conversation_id === conversationId)
  useEffect(() => {
    if (!running || conversationId === null) return
    let alive = true
    // Fresh fire: drop the previous run's tape before the new events land.
    useAgent.getState().resetTape(String(conversationId))
    let offset = 0
    const drainTape = async (final = false) => {
      const res = await getAgentTape(conversationId, offset)
      // `final` still lands after cleanup flipped `alive` — the closing
      // tool_result events must reach the tape too.
      if (!alive && !final) return
      offset = res.offset
      const appendTape = useAgent.getState().appendTape
      const syncTapeQuestion = useAgent.getState().syncTapeQuestion
      for (const ev of res.events) {
        const chunk = tapeChunkForEvent(ev as AgentEvent)
        if (chunk) appendTape(String(conversationId), chunk)
        // #93: a taped ask_user opens the live question card (and its
        // tool_result / turn-terminal events close it) — same store the
        // interactive stream writes, so the answer path is identical.
        syncTapeQuestion(tapeQuestionAction(ev as AgentEvent, String(conversationId)))
      }
      // Run over: the final pull must still have cleared any card the run
      // left behind (the tape's closing events do this; belt-and-braces).
      if (!res.running) {
        useAgent.getState().setPendingQuestion((q) =>
          q && q.convKey === String(conversationId) ? null : q,
        )
      }
    }
    const pull = () =>
      getMessages(conversationId)
        .then((rows) => {
          if (alive) useAgent.getState().loadHistory(conversationId, rows)
        })
        .catch(() => {})
    void pull()
    void drainTape().catch(() => {})
    const t = window.setInterval(pull, 2500)
    const tapeTimer = window.setInterval(() => void drainTape().catch(() => {}), 500)
    return () => {
      alive = false
      window.clearInterval(t)
      window.clearInterval(tapeTimer)
      getMessages(conversationId)
        .then((rows) => useAgent.getState().loadHistory(conversationId, rows))
        .catch(() => {})
      void drainTape(true).catch(() => {})
    }
  }, [running, conversationId])
  return null
}

// Fire-time spoken briefings (#296). A scheduled fire emits its briefing
// onto the conversation's tape; this watcher is the speech consumer the
// interactive stream has and the scheduled path never had. Per-agent
// say_mode (maintainer decision on the issue, default 'arrival'):
//
//   arrival — speak as the fire emits it, background chat or not (the
//             scheduler lives in the app process, so app-closed is
//             already silent by construction);
//   visible — hold the briefing until the conversation becomes the
//             on-screen one, then speak it once.
//
// Both modes ride the same serialized SpeechPlayer queue the interactive
// narrate effect uses (3-deep pending lane, supersede/stop aware) — no
// new audio machinery. No double-speak exists by construction: the
// narrate effect only engages during INTERACTIVE turns (streaming never
// goes true for a fire), so the watcher is the only speaker on this path.

/** Module-level ledger of say texts already processed, per conversation.
 *  The tape cursor's offset resume is the real guard (the buffer never
 *  replays old events); this is the belt-and-braces that also survives a
 *  cursor reset (e.g. the buffer reset between fires) colliding with a
 *  still-identical briefing text. Pruned FIFO-ish like the #237 latch. */
const fireSaySeen = new Map<string, true>()
const FIRE_SAY_LEDGER_CAP = 200
export function _resetFireSayLedgerForTests(): void {
  fireSaySeen.clear()
}
function markFireSay(convKey: string, text: string): void {
  fireSaySeen.set(`${convKey}\u0000${text}`, true)
  if (fireSaySeen.size > FIRE_SAY_LEDGER_CAP) {
    const it = fireSaySeen.keys()
    for (let i = 0; i < Math.floor(FIRE_SAY_LEDGER_CAP / 2); i++) {
      const k = it.next()
      if (k.done) break
      fireSaySeen.delete(k.value)
    }
  }
}

/** One parked 'visible'-mode briefing: fires when its conversation becomes
 *  the on-screen one. Keyed by conversation (one hold per fire conversation
 *  — a NEW briefing text replaces the parked one: last-unsaid wins). */
const parkedFireSays = new Map<string, { text: string }>()

/** Consume the say events of one drained fire tape. `onScreen` decides
 *  speak-now (arrival mode, or visible mode with the chat up) vs park. */
function consumeFireSayEvents(
  convId: number,
  events: Array<{ type: string; text?: string }>,
  onScreen: boolean,
  sayMode: 'arrival' | 'visible',
): void {
  const convKey = String(convId)
  for (const ev of events) {
    if (ev.type !== 'say') continue
    const text = (ev.text ?? '').trim()
    if (!text) continue
    const dedupeKey = `${convKey}\u0000${text}`
    if (fireSaySeen.has(dedupeKey)) continue
    markFireSay(convKey, text)
    if (sayMode === 'arrival' || onScreen) {
      useTts.getState().speakMessage(`fire-${convKey}`, text, text)
    } else {
      parkedFireSays.set(convKey, { text })
    }
  }
}

/** Drain the parked 'visible' holds whose conversation is now on screen. */
function drainParkedFireSays(onScreenKey: string | null): void {
  if (onScreenKey === null || parkedFireSays.size === 0) return
  const parked = parkedFireSays.get(onScreenKey)
  if (!parked) return
  parkedFireSays.delete(onScreenKey)
  useTts.getState().speakMessage(`fire-${onScreenKey}`, parked.text, parked.text)
}

/** App-level watcher: speaks scheduled fires' spoken briefings (#296).
 *  Mounted once in App, next to AgentChatLiveFollow. Polls ONLY while some
 *  agent is running, and only the RUNNING agents' conversations — a fire
 *  is the sole producer of fire-tape say events, so the poll budget is
 *  zero when nothing is in flight. */
export function AgentSayWatcher() {
  const agents = useAgent((s) => s.agents)
  const conversationId = useAgent((s) => s.conversationId)
  const running = agents.filter((a) => a.running && a.conversation_id)
  const runningKey = running.map((a) => `${a.id}:${a.conversation_id}:${a.say_mode ?? 'arrival'}`).join('|')
  useEffect(() => {
    if (running.length === 0) return
    let alive = true
    const cursors = new Map<number, number>()
    const sayModeOf = new Map<number, 'arrival' | 'visible'>()
    for (const a of running) {
      cursors.set(a.conversation_id, 0)
      sayModeOf.set(a.conversation_id, a.say_mode === 'visible' ? 'visible' : 'arrival')
    }
    const tick = () => {
      if (!alive) return
      for (const [cid, after] of cursors) {
        getAgentTape(cid, after)
          .then((res) => {
            if (!alive) return
            cursors.set(cid, res.offset)
            const mode = sayModeOf.get(cid) ?? 'arrival'
            const onScreen = conversationId === cid
            consumeFireSayEvents(cid, res.events as Array<{ type: string; text?: string }>, onScreen, mode)
          })
          .catch(() => {})
      }
    }
    tick()
    const t = window.setInterval(tick, 1000)
    return () => {
      alive = false
      window.clearInterval(t)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runningKey, conversationId])
  // Parked 'visible' briefings speak when the conversation becomes the
  // on-screen one — this effect is the "became visible" edge.
  useEffect(() => {
    drainParkedFireSays(conversationId === null ? null : String(conversationId))
  }, [conversationId])
  return null
}

/** Global agent step budget (issue #838): the cap applied to every model
 *  without its own per-model entry (Settings → Providers → a model row
 *  overrides this). '' = untouched (the shipped default applies); a value
 *  overrides the global; 0 = unlimited at any level. The draft is shipped
 *  through the Settings modal's Save payload (max_steps), not on blur. */
export function StepBudgetSettingsCard({
  draft,
  onChange,
}: {
  draft: number | ''
  onChange: (v: number | '') => void
}) {
  return (
    <SettingsCard title="Step budget" className="col-span-4">
      <label className="block text-xs text-zinc-300">Max steps</label>
      <input
        type="number"
        min="0"
        className={`${settingsInputCls} w-32 shrink-0`}
        value={draft}
        onChange={(e) =>
          onChange(e.target.value === '' ? '' : Number(e.target.value))
        }
        aria-label="Global max steps"
        title="Steps per turn before the step-budget message fires. '' = the shipped default; 0 = unlimited."
      />
      <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
        Global cap for every model without its own per-model entry (Settings →
        Providers → a model row overrides this). 0 = unlimited.
      </p>
    </SettingsCard>
  )
}

/** Settings card: the Windows Sandbox toggle (issue #112). Mirrors the
 *  saved `sandbox.enabled` config flag and probes /api/sandbox/status for
 *  feature availability; when the Windows feature is missing it renders the
 *  enable command and the BIOS virtualization hint. Toggling off only flips
 *  the config flag — it never disables the Windows feature destructively. */
export function SandboxSettingsCard() {
  // Windows-only capability (the disposable VM is a Windows fact; the
  // backend sandbox module gates every path on os.name == "nt"). On other
  // platforms the whole section does not exist — not even its status fetch.
  // The guard sits BEFORE the hooks so a Linux/macOS mount never registers
  // them (an effect after a null render would still run and poll).
  if (!isWindowsPlatform()) return null

  const [enabled, setEnabled] = useState(true)
  const [status, setStatus] = useState<SandboxStatus | null>(null)

  useEffect(() => {
    getConfig()
      .then((c) => setEnabled(c.sandbox?.enabled !== false))
      .catch(() => {})
    getSandboxStatus()
      .then(setStatus)
      .catch(() => setStatus(null))
  }, [])

  const toggle = async (next: boolean) => {
    setEnabled(next)
    try {
      await updateConfig({ sandbox: { enabled: next } })
    } catch {
      setEnabled(!next)
    }
  }

  return (
    <div className="space-y-1.5">
      <label className="flex items-center gap-2 text-xs text-zinc-300">
        <input
          type="checkbox"
          className="accent-blue-600"
          checked={enabled}
          onChange={(e) => void toggle(e.target.checked)}
        />
        Windows Sandbox
      </label>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        Disposable Windows VMs the agent can start for live verification and isolated GUI work.
        Only you can change this from the Settings window; the agent is not given this toggle.
        Turning this off never disables the Windows feature itself.
      </p>
      {status && !status.available && (
        <div className="space-y-1 rounded   bg-amber-500/10 p-2 text-[10px] leading-relaxed text-amber-300">
          <p>
            Windows Sandbox is not enabled in Windows. Run this in an elevated PowerShell and
            reboot:
          </p>
          <code className="block font-mono text-amber-200">
            {status.enable_command ||
              "Enable-WindowsOptionalFeature -Online -FeatureName 'Containers-DisposableClientVM' -All"}
          </code>
          <p className="text-amber-300/90">
            {status.bios_hint ||
              'This also requires virtualization to be enabled in the BIOS/UEFI (Intel VT-x / AMD-V).'}
          </p>
        </div>
      )}
    </div>
  )
}

/** Settings card: the GLOBAL persistent-memory toggle (issue #169). Memory
 *  is opt-in (default OFF): enabling exposes memory_save/read/delete and the
 *  prompt block. Disabling preserves the on-disk store under ~/.yaah/memory/. */
export function MemoryToggle() {
  const [enabled, setEnabled] = useState(false)
  // Not-loaded-yet and in-flight-save guard (CodeRabbit return trip): a slow
  // initial GET must not overwrite a just-saved value, and overlapping PUTs
  // could leave the saved value different from the displayed one.
  const [loaded, setLoaded] = useState(false)
  const [pending, setPending] = useState(false)
  // Return trip #2: if the initial load fails we must NOT show OFF as if it
  // were the persisted state — keep the checkbox disabled and surface why.
  const [loadError, setLoadError] = useState(false)

  useEffect(() => {
    getConfig()
      .then((c) => {
        setEnabled(c.memory?.enabled === true)
        setLoaded(true)
        setLoadError(false)
      })
      .catch(() => {
        // Deliberately leave `loaded` false: an unchecked box here would
        // falsely read as "memory disabled" while the backend still
        // exposes memory tools.
        setLoadError(true)
      })
  }, [])

  const toggle = async (next: boolean) => {
    if (pending) return
    setPending(true)
    setEnabled(next)
    try {
      await updateConfig({ memory: { enabled: next } })
    } catch {
      // The PUT may have landed even though its response was lost; reconcile
      // against the persisted value instead of assuming failure.
      try {
        const c = await getConfig()
        setEnabled(c.memory?.enabled === true)
      } catch {
        setEnabled(!next)
      }
    } finally {
      setPending(false)
    }
  }

  if (loadError) {
    return (
      <div className="space-y-1.5">
        <label className="flex items-center gap-2 text-xs text-zinc-300">
          <input type="checkbox" className="accent-blue-600" checked={false} disabled />
          Enable persistent memory
        </label>
        <p className="text-[10px] leading-relaxed text-red-400" role="alert">
          Could not load the saved memory setting; the toggle is disabled so it cannot
          misrepresent the persisted state. Reopen Settings to retry.
        </p>
      </div>
    )
  }

  return (
    <div className="space-y-1.5">
      <label className="flex items-center gap-2 text-xs text-zinc-300">
        <input
          type="checkbox"
          className="accent-blue-600"
          checked={enabled}
          disabled={!loaded || pending}
          onChange={(e) => void toggle(e.target.checked)}
        />
        Enable persistent memory
      </label>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        Lets the agent save and recall per-project facts. Memories live in ~/.yaah/memory/;
        disabling removes the tools from new turns but preserves everything on disk. Applies
        to new turns and sessions.
      </p>
    </div>
  )
}

/** Settings card: the GLOBAL scheduled-run retry preference (issue #41). */
function AgentsSettingsSection() {
  const [rc, setRc] = useState('2')
  const [rb, setRb] = useState('5')
  const [saved, setSaved] = useState(false)

  useEffect(() => {
    listAgents()
      .then((p) => {
        setRc(String(p.retry.retry_count))
        setRb(String(p.retry.retry_backoff_minutes))
      })
      .catch(() => {})
  }, [])

  const save = async () => {
    await setAgentRetry(parseInt(rc, 10) || 0, parseInt(rb, 10) || 5)
    setSaved(true)
    window.setTimeout(() => setSaved(false), 1500)
  }

  return (
    <>
      <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-zinc-500">
        Scheduled agents
      </h3>
      <p className="mb-2 text-[10px] leading-relaxed text-zinc-600">
        Agents are created from the silhouette icon on each workspace in the sidebar. Failed runs
        retry with backoff, globally:
      </p>
      <div className="flex items-center gap-1.5">
        <label className="text-[10px] text-zinc-500">
          retry
          <input
            className={`ml-1 w-12 ${agentInputCls}`}
            value={rc}
            onChange={(e) => setRc(e.target.value)}
            aria-label="Retry count"
          />
        </label>
        <label className="text-[10px] text-zinc-500">
          times, backoff
          <input
            className={`ml-1 w-12 ${agentInputCls}`}
            value={rb}
            onChange={(e) => setRb(e.target.value)}
            aria-label="Backoff minutes"
          />
        </label>
        <span className="text-[10px] text-zinc-500">min</span>
        <button
          className="ml-auto rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
          onClick={() => void save()}
        >
          {saved ? 'Saved ✓' : 'Save'}
        </button>
      </div>
    </>
  )
}

/** One settings group: mono micro-label header, hairline frame, compact
 *  body. Cards are flat (no fill, no shadow) — hairlines do the grouping. */
/** Image generation (sd-server): endpoint + default size + live Test
 *  probe (SaySettingsCard precedent). Rendered in Settings -> Connect.
 *  Blank endpoint = unconfigured = no generate_image tool. */
export function ImageGenSettingsCard({
  imageGen,
  onChange,
}: {
  imageGen: { provider: string; api_base: string }
  onChange: (next: { provider: string; api_base: string }) => void
}) {
  const [testState, setTestState] = useState<'idle' | 'busy'>('idle')
  const [testResult, setTestResult] = useState<string | null>(null)
  const [testOk, setTestOk] = useState(false)
  // LoRA scan notice (#398): the backend scans when the provider is saved
  // (background, never blocking); poll briefly for its outcome so the
  // notice appears without a Settings revisit. NEVER an error path.
  const [loraNotice, setLoraNotice] = useState<string | null>(null)
  useEffect(() => {
    if (!imageGen.api_base.trim()) {
      setLoraNotice(null)
      return
    }
    let dead = false
    let tries = 0
    const tick = async () => {
      try {
        const r = await getLoraCatalog()
        if (!dead && r.notice) setLoraNotice(r.notice)
        if (!dead && !r.notice && r.count > 0) setLoraNotice(null)
      } catch {
        // catalog unavailable (old backend): silence, never an error
      }
    }
    void tick()
    const iv = window.setInterval(() => {
      tries += 1
      if (dead || tries > 12) {
        window.clearInterval(iv)
        return
      }
      void tick()
    }, 2500)
    return () => {
      dead = true
      window.clearInterval(iv)
    }
  }, [imageGen.api_base])
  const test = async () => {
    setTestState('busy')
    setTestResult(null)
    try {
      const r = await probeImageProvider(imageGen.api_base)
      setTestOk(!!r.ok)
      setTestResult(
        r.ok
          ? `ok - sd-server reachable (${(r.models ?? []).join(', ')})`
          : (r.error ?? 'unreachable'),
      )
    } catch (e) {
      setTestOk(false)
      setTestResult((e as Error).message)
    }
    setTestState('idle')
  }
  return (
    <SettingsCard title="Image generation" className="col-span-4">
      <div className="space-y-1.5">
        <div className="flex items-center gap-1.5">
          <input
            className={`${settingsInputCls} flex-1`}
            value={imageGen.api_base}
            placeholder="http://127.0.0.1:1234 (stable-diffusion.cpp server)"
            onChange={(e) => onChange({ ...imageGen, api_base: e.target.value })}
          />
          <button
            className="rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-300 hover:bg-zinc-700 disabled:opacity-50"
            disabled={testState === 'busy' || !imageGen.api_base.trim()}
            onClick={test}
          >
            {testState === 'busy' ? '…' : 'Test'}
          </button>
        </div>
        {testResult && (
          <p className={`font-mono text-[10px] ${testOk ? 'text-emerald-400' : 'text-red-400'}`}>
            {testResult}
          </p>
        )}
        {loraNotice && (
          <p className="font-mono text-[10px] text-amber-400" role="status">
            {loraNotice}
          </p>
        )}
        <p className="font-mono text-[10px] text-zinc-600">
          {imageGen.api_base.trim()
            ? 'generate_image tool is available to the agent.'
            : 'Blank = image generation off (no generate_image tool).'}
        </p>

      </div>
    </SettingsCard>
  )
}

function SettingsCard({
  title,
  className = '',
  children,
}: {
  title: string
  className?: string
  children: React.ReactNode
}) {
  return (
    <section className={`rounded-lg   p-3 ${className}`}>
      <h3 className="mb-2.5 font-mono text-[10px] font-medium uppercase tracking-[0.1em] text-zinc-500">
        {title}
      </h3>
      {children}
    </section>
  )
}

/** Pull the backend's actionable message out of a failed install call.
 *  The api() layer throws `"<status>: <raw body>"`; the install route's
 *  expected failures carry {detail: {code, message}} (hash mismatch,
 *  download failure, installer failure, slot conflict) whose message is
 *  the actionable text — prefer it, fall back to the thrown text. */
function interceptorInstallErrorMessage(e: unknown): string {
  const raw = e instanceof Error ? e.message : String(e)
  const m = /\d+: (.+)$/s.exec(raw)
  if (m) {
    try {
      const detail = (JSON.parse(m[1]) as { detail?: { code?: string; message?: string } | string })
        ?.detail
      if (typeof detail === 'string') return detail
      if (detail?.message) return `${detail.code ?? 'install failed'}: ${detail.message}`
    } catch {
      /* not the JSON error shape: show the raw text below */
    }
  }
  return raw
}

/** Browser control card (issue #635, spec #630): the Windows-only surface
 *  for the baked Interceptor capability. A status chip speaks the
 *  manager's three-state vocabulary — "not installed" / "installed,
 *  extension missing" (the remaining step is the user's: load the
 *  unpacked extension in Chrome) / "ready" — and the Install button runs
 *  the whole setup: download the pinned installer, verify its SHA-256,
 *  run it silently, junction the skill packs. Disabled while in-flight;
 *  on success the chip refreshes from the returned post-install status;
 *  on failure the actionable error is shown and the button re-arms
 *  (retry is a safe idempotent re-click). After a successful install the
 *  guided panel (t6-guided-panel, #636) opens by itself: numbered Chrome
 *  steps, the real unpacked-extension folder with a one-click copy, and
 *  a live poll of the status endpoint that runs only while the panel is
 *  visible and stops once the extension is actually detected (the CLI's
 *  own diagnosis -- never a timeout or an assumption). Ignoring or
 *  closing the panel is a valid partial-setup state; reopening works.
 *  Hidden on Linux builds: the
 *  Linux build omits the section entirely (null render). */
export function BrowserControlSettingsCard() {
  // Windows-only capability (the silent Inno Setup installer and the
  // skill junctions are Windows facts): on other platforms the whole
  // section does not exist — not even its status fetch. The guard sits
  // BEFORE the hooks so a Linux mount never registers them (an effect
  // after a null render would still run and poll); the platform cannot
  // change mid-mount, so the hook set is stable per lifetime.
  if (!isWindowsPlatform()) return null

  const [status, setStatus] = useState<InterceptorStatus | null>(null)
  const [statusFailed, setStatusFailed] = useState(false)
  const [installState, setInstallState] = useState<'idle' | 'busy'>('idle')
  const [installError, setInstallError] = useState<string | null>(null)
  const [installNote, setInstallNote] = useState<string | null>(null)
  // Guided panel (t6-guided-panel, #636): open shows the numbered Chrome
  // steps + the real extension folder + a live status poll. It opens by
  // itself right after a successful install (that is the moment the user
  // faces the one manual step) and stays dismissible -- ignoring it is a
  // valid partial-setup state, and reopening works.
  const [panelOpen, setPanelOpen] = useState(false)
  // The poll's one-shot flip: once the panel has been open (its effect
  // ran) and the status lands ready, the green confirmation line shows.
  // A mount that is already ready never shows it (the panel never ran),
  // and a manual dismissal before detection shows nothing (not ready).
  const panelWasOpenRef = useRef(false)
  const [pathCopied, setPathCopied] = useState(false)
  // Status-request generation: bumped whenever the install flow is
  // started, and captured by each status fetch. An answer from an older
  // generation (the mount GET still in flight when the user already
  // installed, or its error) is dropped instead of overwriting the
  // freshly installed state.
  const installGenerationRef = useRef(0)

  // Two fences guard every status answer. installGenerationRef is bumped
  // by the install flow, so an answer from before an install can never
  // land over the installed state. fetchSeqRef is a per-refresh
  // monotonic counter: overlapping refreshes (the 3s poll can start a
  // request before the previous one finished) answer out of order on a
  // slow backend, and only the newest-started request may write state --
  // a slow "ready" landing after a fresh "extension missing" must not
  // resurrect the old status and stop the poll on stale evidence.
  const fetchSeqRef = useRef(0)

  // Returns the in-flight promise so the panel's poll effect can chain a
  // retry (a failed GET must not kill the poll -- the panel stays honest
  // with "live check unavailable" and tries again on the next tick).
  const refresh = useCallback((): Promise<void> => {
    const generation = installGenerationRef.current
    const seq = ++fetchSeqRef.current
    const promise = getInterceptorStatus()
      .then((s) => {
        if (generation !== installGenerationRef.current) return
        if (seq !== fetchSeqRef.current) return // superseded by a newer GET
        setStatus(s)
        setStatusFailed(false)
      })
      .catch(() => {
        if (generation !== installGenerationRef.current) return
        if (seq !== fetchSeqRef.current) return // superseded by a newer GET
        /* status unavailable (backend down): say so instead of showing a
           wrong state; the Install button stays available to retry */
        setStatusFailed(true)
      })
    return promise
  }, [])

  // The three-state chip vocabulary, from the manager's contract. An
  // unrecognised combination reads as "not installed" (fail open toward
  // the one state where pressing Install is always correct). Derived
  // BEFORE the poll effect: the panel's active condition speaks this
  // vocabulary (stop when the install disappears, pause when ready).
  const installed = status?.installed === 'installed'
  const ready = installed && status?.extension === 'ready'

  useEffect(() => {
    refresh()
  }, [refresh])

  // The guided panel's live poll: runs ONLY while the panel is visible
  // AND the section still speaks the installed vocabulary -- if
  // Interceptor is uninstalled externally while the panel is open, the
  // render hides the panel (and the poll must stop with it, or an
  // invisible interval would keep hitting the status endpoint every
  // 3s). One poll fires the moment the panel opens (an extension may
  // have been loaded while an install ran), then every 3s -- and the
  // interval is dropped for good once a poll lands ready (actual
  // extension detection -- the bare throw on a failed GET -- is the only
  // thing that can turn the panel green; a timeout or an assumption
  // cannot). A failed GET (backend restarting) retries on the next tick,
  // so the poll self-heals instead of dying silently.
  useEffect(() => {
    if (!panelOpen || !installed || ready) return
    panelWasOpenRef.current = true
    refresh().catch(() => {}) // failed GET retries on the next tick
    const timer = window.setInterval(() => {
      refresh().catch(() => {})
    }, 3000)
    return () => window.clearInterval(timer)
  }, [panelOpen, installed, ready, refresh])

  const chip = ready
    ? { label: 'ready', cls: 'text-emerald-400', dot: 'bg-emerald-500' }
    : installed
      ? { label: 'installed — extension missing', cls: 'text-amber-400', dot: 'bg-amber-500' }
      : { label: 'not installed', cls: 'text-zinc-500', dot: 'bg-zinc-600' }

  const install = async () => {
    // Bump the generation BEFORE the request: a status GET still in
    // flight from the mount (or its error) must not land over the
    // install outcome once it resolves mid-install.
    installGenerationRef.current += 1
    setInstallState('busy')
    setInstallError(null)
    setInstallNote(null)
    setStatusFailed(false)
    try {
      const result: InterceptorInstallResult = await installInterceptor()
      // The route answers with the post-install status: refresh the chip
      // from it directly (no second round-trip). The nested status has
      // no `pinned` (only the GET attaches the manifest) -- keep the
      // manifest already shown.
      setStatus({ ...result.status, pinned: status?.pinned ?? null })
      if (!result.did_install && result.note) setInstallNote(result.note)
      // Right after a successful install the one remaining step is the
      // user's (loading the unpacked extension): open the guided panel
      // for them. The stale mount GET is already generation-fenced at
      // this point, so nothing older can reopen it. An install whose
      // post-install state already reads ready (extension loaded while
      // YAAH was closed) leaves the panel alone.
      if (result.status.extension !== 'ready') setPanelOpen(true)
    } catch (e) {
      // Failure keeps the actionable message and re-arms the button.
      setInstallError(interceptorInstallErrorMessage(e))
      // The mount GET was fenced at click time, so without a refill the
      // chip would stay empty (reading as "not installed") for the whole
      // mount -- including on an already-installed machine. Fetch fresh
      // status for THIS generation; a newer install click bumps the
      // generation again, so a late answer here can never bury a newer
      // outcome.
      refresh()
    }
    setInstallState('idle')
  }

  return (
    <SettingsCard title="Browser control" className="col-span-4">
      <div className="space-y-1.5">
        <div className="flex items-center gap-2">
          <span
            className={`inline-flex items-center gap-1.5 font-mono text-[10px] ${chip.cls}`}
            role="status"
            aria-label={`Browser control status: ${chip.label}`}
          >
            <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${chip.dot}`} />
            {chip.label}
          </span>
          {status?.version && (
            <span className="font-mono text-[10px] text-zinc-600">Interceptor {status.version}</span>
          )}
          {installed && (
            <span className="font-mono text-[10px] text-zinc-500">
              skills linked {status?.skill_links_summary}
            </span>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <button
            className="rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-300 hover:bg-zinc-700 disabled:opacity-50"
            disabled={installState === 'busy'}
            onClick={install}
          >
            {installState === 'busy' ? 'Installing…' : 'Install'}
          </button>
          <span className="font-mono text-[10px] text-zinc-600">
            {statusFailed
              ? 'status unavailable — the backend may be restarting'
              : status?.pinned
                ? `pins Interceptor ${status.pinned.version} — downloaded at install time, SHA-256 verified before it runs`
                : 'downloads the pinned Interceptor browser-only build and links its skills'}
          </span>
        </div>
        {installNote && (
          <p className="font-mono text-[10px] text-zinc-500" role="note">
            {installNote}
          </p>
        )}
        {installed && (!ready || panelWasOpenRef.current) && (
          <div className="pt-1">
            {ready ? (
              /* Detected: the chip above flipped green and the panel's
                 remaining job is a plain confirmation -- the steps and
                 the poll are over. A mount that was ready from the start
                 never shows any of this (panelWasOpenRef stays false). */
              <p className="font-mono text-[10px] text-emerald-400" role="status">
                done: browser control is ready
              </p>
            ) : (
              <>
                <button
                  className="rounded px-1.5 py-0.5 font-mono text-[10px] text-amber-400 hover:bg-zinc-800"
                  aria-expanded={panelOpen}
                  onClick={() => setPanelOpen((v) => !v)}
                >
                  {panelOpen ? 'hide setup steps ▴' : 'show setup steps ▾'}
                </button>
                {panelOpen && (
                  <div className="mt-1.5 space-y-1.5 rounded border border-zinc-800 p-2" data-testid="guided-panel">
                    <p className="font-mono text-[10px] text-zinc-400">
                      Load the unpacked extension in Chrome:
                    </p>
                    <ol className="list-inside list-decimal space-y-0.5 font-mono text-[10px] text-zinc-400">
                      <li>
                        open <span className="text-zinc-300">chrome://extensions</span>, enable{' '}
                        <span className="text-zinc-300">Developer mode</span>
                      </li>
                      <li>
                        click <span className="text-zinc-300">Load unpacked</span>
                      </li>
                      <li>pick the folder below</li>
                    </ol>
                    {status?.extension_path ? (
                      <div className="flex items-center gap-1.5">
                        <code
                          className="min-w-0 flex-1 truncate font-mono text-[10px] text-zinc-500"
                          title={status.extension_path}
                        >
                          {status.extension_path}
                        </code>
                        <button
                          className="shrink-0 rounded px-1.5 py-0.5 font-mono text-[10px] text-zinc-400 hover:bg-zinc-700 hover:text-zinc-200"
                          onClick={() => {
                            navigator.clipboard
                              ?.writeText(status.extension_path!)
                              .then(() => {
                                setPathCopied(true)
                                window.setTimeout(() => setPathCopied(false), 1200)
                              })
                              .catch(() => {})
                          }}
                        >
                          {pathCopied ? 'copied!' : 'copy path'}
                        </button>
                      </div>
                    ) : (
                      <p className="font-mono text-[10px] text-zinc-600">
                        extension folder not found — Interceptor may not be installed
                      </p>
                    )}
                    <p className="font-mono text-[10px] text-zinc-500" role="note">
                      {statusFailed
                        ? 'live check unavailable — the backend may be restarting'
                        : 'watching for the extension — this flips green the moment Chrome loads it'}
                    </p>
                  </div>
                )}
              </>
            )}
          </div>
        )}
        {installError && (
          <p className="font-mono text-[10px] text-red-400" role="alert">
            {installError}
          </p>
        )}
      </div>
    </SettingsCard>
  )
}
/** Shared field chrome: raised fill, hairline border, blue focus border.
 *  Width is set per-use (w-full / flex-1 / fixed). */
const settingsInputCls =
  'rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-100 focus:border-zinc-500 focus:outline-none'

/** #295: narrator personas for the spoken briefings. Shared between the
 *  Voice-tab picker and its component tests; mirrors the backend enum in
 *  loop.SAY_PERSONAS (unknown/unset values read neutral server-side, so
 *  the picker falls back the same way). */
export const SAY_PERSONA_OPTIONS = [
  { value: 'neutral', label: 'Neutral (default)' },
  { value: 'jester', label: 'Jester — playful puns and asides' },
  { value: 'elitest', label: 'Elitest — smug about the bug, not you' },
] as const

/** #231: the remote narration voice picker, isolated for component tests
 *  (the SaySettingsCard precedent). With a server list: a select mirroring
 *  local mode, keeping the saved voice selectable even when the server
 *  doesn't offer it. Without one: the original free-text input — OpenAI
 *  has no voices endpoint, so an empty list is normal, not an error. */
export function RemoteVoiceField({
  voiceDraft,
  voices,
  probing,
  onChange,
}: {
  voiceDraft: string
  voices: string[]
  probing: boolean
  onChange: (v: string) => void
}) {
  if (voices.length === 0) {
    return (
      <input
        className={`${settingsInputCls} w-full`}
        value={voiceDraft}
        onChange={(e) => onChange(e.target.value)}
        placeholder={probing ? 'probing voices…' : 'voice (server-validated, e.g. af_heart)'}
        aria-label="Read-aloud voice"
      />
    )
  }
  return (
    <select
      className={`${settingsInputCls} w-full`}
      value={
        voices.includes(voiceDraft)
          ? voiceDraft
          : voiceDraft.trim() === ''
            ? voices[0]
            : voiceDraft
      }
      onChange={(e) => onChange(e.target.value)}
      aria-label="Read-aloud voice"
      title="Voices from the server's /voices endpoint"
    >
      {!voices.includes(voiceDraft) && voiceDraft.trim() !== '' && (
        <option value={voiceDraft}>{voiceDraft} (saved)</option>
      )}
      {voices.map((v) => (
        <option key={v} value={v}>
          {v}
        </option>
      ))}
    </select>
  )
}

/** The model value remote requests should actually send (#449 review):
 *  a blank draft DISPLAYS the first discovered model (RemoteModelField's
 *  dropdown fallback) but would save/send '' - and the backend would
 *  then substitute its own default ("kokoro"), which the server can
 *  reject. Derive the effective choice instead; the draft itself is
 *  never auto-overwritten. */
export function effectiveRemoteModel(modelDraft: string, models: string[]): string {
  if (modelDraft.trim() !== '') return modelDraft
  return models.length > 0 ? models[0] : modelDraft
}

/** #448: the remote narration model field — a dropdown when the server
 *  lists models at the standard /v1/models, free-text otherwise. Mirrors
 *  RemoteVoiceField exactly: the saved draft stays selectable ("(saved)")
 *  even when the list dropped it, and an empty draft falls to the first
 *  server entry. The draft is never auto-overwritten. */
export function RemoteModelField({
  modelDraft,
  models,
  probing,
  onChange,
}: {
  modelDraft: string
  models: string[]
  probing: boolean
  onChange: (v: string) => void
}) {
  if (models.length === 0) {
    return (
      <input
        className={`${settingsInputCls} w-28 shrink-0`}
        value={modelDraft}
        onChange={(e) => onChange(e.target.value)}
        placeholder={probing ? 'probing models…' : 'model'}
        aria-label="Remote narration model"
      />
    )
  }
  return (
    <select
      className={`${settingsInputCls} min-w-0 flex-1`}
      value={
        models.includes(modelDraft)
          ? modelDraft
          : modelDraft.trim() === ''
            ? models[0]
            : modelDraft
      }
      onChange={(e) => onChange(e.target.value)}
      aria-label="Remote narration model"
      title="Models from the server's /v1/models endpoint"
    >
      {!models.includes(modelDraft) && modelDraft.trim() !== '' && (
        <option value={modelDraft}>{modelDraft} (saved)</option>
      )}
      {models.map((m) => (
        <option key={m} value={m}>
          {m}
        </option>
      ))}
    </select>
  )
}

/** #207: the spoken-briefing toggles as an isolated card (the Settings
 *  modal's Voice tab embeds it; the card is exported for component tests,
 *  same precedent as SandboxSettingsCard). */
export function SaySettingsCard({
  sayEmissions,
  sayInChat,
  sayPersona,
  onSayEmissions,
  onSayInChat,
  onSayPersona,
}: {
  sayEmissions: boolean
  sayInChat: boolean
  /** #295: narrator persona for the spoken briefings; the picker greys
   *  out with the rest of the card when emissions are off. */
  sayPersona: string
  onSayEmissions: (on: boolean) => void
  onSayInChat: (on: boolean) => void
  onSayPersona: (persona: string) => void
}) {
  const personaValue = SAY_PERSONA_OPTIONS.some((p) => p.value === sayPersona)
    ? sayPersona
    : 'neutral'
  return (
    <SettingsCard title="Spoken briefings" className="col-span-2">
      <div className="space-y-1.5">
        <label className="flex items-center gap-2 text-xs text-zinc-300">
          <input
            type="checkbox"
            className="accent-blue-600"
            checked={!sayEmissions}
            onChange={(e) => {
              const off = e.target.checked
              onSayEmissions(!off)
              if (off) onSayInChat(false)
            }}
          />
          Disable &lt;say&gt; emissions
        </label>
        <label
          className={`flex items-center gap-2 text-xs text-zinc-300 ${sayEmissions ? '' : 'opacity-50'}`}
        >
          <input
            type="checkbox"
            className="accent-blue-600"
            checked={sayInChat}
            disabled={!sayEmissions}
            onChange={(e) => onSayInChat(e.target.checked)}
          />
          Show &lt;say&gt; emissions in chat
        </label>
        <label
          className={`flex items-center gap-2 text-xs text-zinc-300 ${sayEmissions ? '' : 'opacity-50'}`}
        >
          Narrator persona
          <select
            className={`${settingsInputCls} min-w-0 flex-1`}
            value={personaValue}
            disabled={!sayEmissions}
            onChange={(e) => onSayPersona(e.target.value)}
            aria-label="Narrator persona"
          >
            {SAY_PERSONA_OPTIONS.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
        Disabling emissions drops the spoken-briefing instruction from the system
        prompt (saves output tokens on every turn) and stops narration briefings —
        playback mute is separate, under Read aloud. The in-chat option renders the
        spoken line under its message as a reading aid; briefings are not stored,
        so only live-streamed ones show. The persona colors only what the voice
        says — chat text is never written in character.
      </p>
    </SettingsCard>
  )
}

/** #171 — Interface-scale card: a live 100–200% slider replaces the old
 *  preset buttons. Every change reports immediately (preview-while-dragging
 *  via the ui-scale-changed event); persistence stays on Save/Cancel as
 *  before. Values are quantized through quantizeUiScale (issue #133) so the
 *  zoom never carries subpixel noise into device-pixel rounding. Exported
 *  for isolation (SaySettingsCard precedent). */
export function InterfaceScaleCard({
  scale,
  onChange,
  disabled = false,
}: {
  scale: number
  onChange: (scale: number) => void
  /** Until getConfig() resolves, `scale` is the 1.0 default — keep the slider
   *  inert so a pre-load drag can't strand the wrong "saved" value (#171). */
  disabled?: boolean
}) {
  // Quantize (#133), then clamp to the shipped slider range — the quantizer's
  // own [0.5, 3] envelope is wider than the UI offers end-to-end (#171).
  const value = Math.min(2, Math.max(1, quantizeUiScale(scale)))
  // #274 — drag-length flicker: each onChange previews the zoom, the zoom
  // moves the slider's own hit geometry mid-drag, and the native input
  // re-derives its value from the moved geometry — a self-sustaining loop.
  // Snapshot the pointer→value mapping (track rect) at pointerdown and
  // drive the value from pointer moves against the FROZEN rect while the
  // pointer is down; the browser's re-derived change events are ignored
  // until release. Live preview is kept: every pointermove still reports.
  const dragRectRef = useRef<DOMRect | null>(null)
  // CodeRabbit return trip: the frozen rect is only meaningful while the
  // pointer that started the drag is still down. Track WHICH pointer so a
  // window-level cleanup can ignore unrelated pointers, and so teardown
  // can't be tripped by the wrong event.
  const dragPointerIdRef = useRef<number | null>(null)
  const endDrag = () => {
    dragRectRef.current = null
    dragPointerIdRef.current = null
  }
  useEffect(() => {
    // If the slider goes disabled mid-drag (config load resolving, save in
    // flight), a stale frozen rect must not survive the re-enable.
    if (disabled) endDrag()
    // Window-level teardown: with pointer capture the input may never see
    // pointerup itself (release lands off-element after zoom re-layout),
    // so end the drag from the window, gated on the active pointer id.
    const onRelease = (e: PointerEvent) => {
      if (dragPointerIdRef.current === e.pointerId) endDrag()
    }
    window.addEventListener('pointerup', onRelease)
    window.addEventListener('pointercancel', onRelease)
    return () => {
      window.removeEventListener('pointerup', onRelease)
      window.removeEventListener('pointercancel', onRelease)
      endDrag()
    }
  }, [disabled])
  const scaleAtClientX = (rect: DOMRect, clientX: number) => {
    const ratio = rect.width > 0 ? (clientX - rect.left) / rect.width : 0
    const clamped = Math.min(1, Math.max(0, ratio))
    return Math.min(2, Math.max(1, quantizeUiScale(1 + clamped)))
  }
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p className="min-w-0 text-[10px] text-zinc-600">
        Zoom for the whole app — scales live while you drag; Save keeps it
      </p>
      <div className="flex shrink-0 items-center gap-2">
        <input
          type="range"
          min={1}
          max={2}
          step={0.01}
          value={value}
          aria-label="Interface scale"
          disabled={disabled}
          className="w-40 accent-blue-600"
          onPointerDown={(e) => {
            // CodeRabbit return trip #2: a second pointer landing mid-drag
            // (stray tap, palm touch) must not re-snapshot the geometry or
            // hijack the active pointer id — return early while a drag is
            // already live.
            if (dragPointerIdRef.current !== null) return
            // Freeze the hit geometry for the whole drag: the rect captured
            // here stays authoritative even after zoom re-lays the track.
            dragRectRef.current = e.currentTarget.getBoundingClientRect()
            dragPointerIdRef.current = e.pointerId
            try { e.currentTarget.setPointerCapture(e.pointerId) } catch { /* jsdom */ }
          }}
          onPointerMove={(e) => {
            const rect = dragRectRef.current
            if (rect && dragPointerIdRef.current === e.pointerId) onChange(scaleAtClientX(rect, e.clientX))
          }}
          onPointerUp={(e) => {
            if (dragPointerIdRef.current === e.pointerId) endDrag()
          }}
          onPointerCancel={(e) => {
            if (dragPointerIdRef.current === e.pointerId) endDrag()
          }}
          onChange={(e) => {
            // Mid-drag the native input re-derives its value from the moved
            // geometry — that re-derivation IS the flicker (#274). Our
            // pointermove handler already reported the correct value.
            if (dragRectRef.current) return
            onChange(quantizeUiScale(Number(e.target.value)))
          }}
        />
        <span className="w-10 font-mono text-xs text-zinc-300">{Math.round(value * 100)}%</span>
      </div>
    </div>
  )
}

export function SettingsView({ onClose }: { onClose: () => void }) {
  // Local working copy of the providers map: blank key field = keep saved key
  const overlayPressed = useRef(false)
  useEffect(() => {
    const onWindowMouseup = () => { overlayPressed.current = false; };
    window.addEventListener('mouseup', onWindowMouseup);
    return () => window.removeEventListener('mouseup', onWindowMouseup);
  }, []);
  const [providers, setProviders] = useState<Record<string, { api_base: string; model: string; apiKeyInput: string; savedKey: boolean; staticSystemPrompt: boolean }>>({})
  // No longer in Settings — the chat model bar is the sole writer of active_provider.
  const [newName, setNewName] = useState('')
  // Sub-agent routing draft (#383): '' = sub-agent: auto (the parent's
  // model); a value is a complete "provider::model" scope.
  const [subagentProvider, setSubagentProvider] = useState('')
  // #383: model discovery for the sub-agent scope — the same grouped list
  // the primary selectors render from.
  const { byProvider: subagentByProvider } = useModelList()
  const [activeSection, setActiveSection] = useState<string>('connections')
  // The five groups the left nav rail lists. Each carries the accent color
  // its section's controls already own, and the DOM id its content scrolls
  // into view. 'Read aloud' is its own group (not buried in Talk) so it is
  // findable without digging — issue #889.
  const navGroups = [
    { id: 'connections', label: 'Connections', color: '#2563eb' },
    { id: 'voice', label: 'Voice', color: '#38bdf8' },
    { id: 'read-aloud', label: 'Read aloud', color: '#a78bfa' },
    { id: 'agents', label: 'Agents', color: '#34d399' },
    { id: 'system', label: 'System', color: '#8a8a8a' },
  ] as const
  // Per-model agent settings (#111, rebuilt after the draft-overlay
  // regression): ONE authoritative map — model id -> { steps? } —
  // loaded from config and shipped as-is on Save. Absence IS deletion:
  // the payload mirrors this map exactly, so a removed entry stays removed
  // and an edit sticks. steps absent = the 200 default applies. (The old
  // design kept separate overlay drafts and unioned them with the SAVED
  // copy at save time, which resurrected removed entries, dropped edits
  // for models without a saved entry, and stranded phantom rows.)
  const [compMap, setCompMap] = useState<
    Record<string, { steps?: number }>
  >({})
  /** Model ids manually added to a provider's editor this session (the
   *  derived entry list starts from the saved map + the catalog). */
  const [provEntryModels, setProvEntryModels] = useState<Record<string, string[]>>({})
  /** Entries the user removed this session, per provider. Removal must be
   *  remembered per-session because the entry list re-derives from the
   *  saved map whenever the provider re-expands — without this, a removed
   *  row resurrected on reopen (the reported phantom bug). */
  const [removedEntries, setRemovedEntries] = useState<Record<string, string[]>>({})
  // Model catalogs per provider (from /api/models/available, fetched once).
  const [providerModels, setProviderModels] = useState<Record<string, string[]>>({})
  // Resolved (detected) context windows per model id, for pre-filling.
  const [detectedWindows, setDetectedWindows] = useState<Record<string, number | null>>({})
  /** Default per-provider max steps (0 = unlimited). */
  const MAX_STEPS_DEFAULT = 200
  // Interface scale draft (100–200% slider, #171) — applied live on drag,
  // persisted on save.
  const [uiScale, setUiScale] = useState(1.0)
  // Global agent step budget (Settings -> Advanced -> Max steps). '' =
  // untouched (the shipped default applies); a value overrides the global
  // for every model without its own per-model entry (issue #838). 0 =
  // unlimited at any level.
  const [maxStepsDraft, setMaxStepsDraft] = useState<number | ''>('')
  const [presets, setPresets] = useState<Record<string, ProviderPreset>>({})
  // Image generation (sd-server): endpoint + default size drafts; the
  // tool's availability is derived from api_base alone.
  const [imageGen, setImageGen] = useState<{ provider: string; api_base: string }>({
    provider: 'sdcpp',
    api_base: '',
  })
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // The one provider whose fields are open; collapsed rows show a summary.
  const [expanded, setExpanded] = useState<string | null>(null)
  // Provider awaiting removal confirmation (its saved key dies with it).
  const [removeTarget, setRemoveTarget] = useState<string | null>(null)
  // Voice dictation draft: engine choice + cloud (BYOK) credentials + PTT hotkey.
  // Grouped into one object so save/load handle all voice settings atomically.
  const [voiceDraft, setVoiceDraft] = useState<{
    engine: 'local' | 'cloud'
    cloud_endpoint: string
    cloud_key: string
    cloud_key_saved: boolean
    cloud_model: string
    ptt_hotkey: string
  }>({
    engine: 'local',
    cloud_endpoint: '',
    cloud_key: '',
    cloud_key_saved: false,
    cloud_model: '',
    ptt_hotkey: '',
  })
  const [voiceLocalReady, setVoiceLocalReady] = useState(false)
  const [voiceLocalModel, setVoiceLocalModel] = useState<string | null>(null)
  const [capturingHotkey, setCapturingHotkey] = useState(false)
  // Read-aloud (TTS) draft: voice, speed, narration engine, remote endpoint/key,
  // spoken-briefing settings, and notification sounds. Grouped so save/load
  // handle all read-aloud settings atomically.
  const [ttsDraft, setTtsDraft] = useState<{
    voice: string
    speed: number
    say_emissions: boolean
    say_in_chat: boolean
    say_persona: string
    engine: 'local' | 'remote'
    endpoint: string
    key: string
    key_saved: boolean
    model: string
    remote_api: 'openai' | 'moss'
    moss_lang: string
    moss_ref: string
    sounds_enabled: boolean
  }>({
    voice: 'af_heart',
    speed: 1.0,
    say_emissions: true,
    say_in_chat: false,
    say_persona: 'neutral',
    engine: 'local',
    endpoint: '',
    key: '',
    key_saved: false,
    model: 'kokoro',
    remote_api: 'openai',
    moss_lang: 'en',
    moss_ref: '',
    sounds_enabled: true,
  })
  const [ttsTestState, setTtsTestState] = useState<'idle' | 'busy'>('idle')
  const [ttsTestResult, setTtsTestResult] = useState<string | null>(null)
  const [ttsTestOk, setTtsTestOk] = useState(false)
  // Voice discovery (#231): the names the remote server offers, probed on
  // endpoint/key changes. Empty list = free-text fallback (OpenAI has no
  // voices endpoint; absence of a list is normal, never an error).
  const [remoteVoiceList, setRemoteVoiceList] = useState<string[]>([])
  const [remoteModelList, setRemoteModelList] = useState<string[]>([])
  // What remote requests send for the model: the draft, or the first
  // discovered model while the draft is blank (#449 review - Test and
  // Save must send what the dropdown displays).
  const effectiveModel = effectiveRemoteModel(ttsDraft.model, remoteModelList)
  const [remoteProbing, setRemoteProbing] = useState(false)
  // Notification chimes (#29): mute toggle, default ON.
  const [, setSoundsUi] = useState(true)
  const [ttsModelReady, setTtsModelReady] = useState(false)
  const [ttsDownloading, setTtsDownloading] = useState(false)
  const [ttsDlPct, setTtsDlPct] = useState<number | null>(null)
  const [ttsDlErr, setTtsDlErr] = useState<string | null>(null)
  const previewVoice = useTts((s) => s.previewVoice)
  // Playback failures (preview or chat) surface here too — the toggle
  // tooltip is invisible when the user is inside Settings.
  const ttsUiError = useTts((s) => s.error)
  // LAN hosting draft: hosting enabled, passphrase, display name.
  const [remoteDraft, setRemoteDraft] = useState<{
    hosting_enabled: boolean
    passphrase: string
    display_name: string
  }>({
    hosting_enabled: true,
    passphrase: '',
    display_name: '',
  })
  // Config load state: Save stays disabled until a load SUCCEEDED — saving
  // the empty initial copy would wipe every stored provider (the merge
  // treats an absent provider as deleted).
  const [loaded, setLoaded] = useState(false)

  // Esc closes, matching PreviewModal and the dialog shells — but the
  // removal confirm consumes Esc first, so it never dismisses two layers.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (removeTarget) setRemoveTarget(null)
        else onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, removeTarget])

  // #171: the slider previews live, so closing without Save (Cancel, Esc,
  // backdrop) must restore the persisted zoom. The persisted value is stored
  // at load time and updated when Save succeeds, so unmount can re-emit it
  // synchronously — no async re-fetch on the way out: a rejected fetch can't
  // strand the preview zoom, and a late response from a closed modal can't
  // overwrite a newer modal's preview. A StrictMode dev double-mount fires
  // this once extra, which is harmless: it re-applies the persisted value
  // that was already on screen.
  const scaleSavedRef = useRef(1.0)
  const scaleDirtyRef = useRef(false)
  useEffect(() => {
    return () => {
      if (scaleDirtyRef.current) {
        window.dispatchEvent(
          new CustomEvent('ui-scale-changed', { detail: { scale: scaleSavedRef.current } }),
        )
      }
    }
  }, [])

  useEffect(() => {
    // Retry the config load: the backend can be momentarily busy (or still
    // starting), and a failed load that looks like "no providers" is a
    // wipe-in-waiting.
    const loadConfig = async () => {
      for (let attempt = 0; attempt < 4; attempt++) {
        try {
          const c = await getConfig()
          const next: typeof providers = {}
          for (const [name, p] of Object.entries(c.providers)) {
            next[name] = {
              api_base: p.api_base,
              model: p.model,
              apiKeyInput: '',
              savedKey: p.api_key === 'set',
              staticSystemPrompt: true, // unconditional (issue #390)
            }
          }
          setProviders(next)
          setSubagentProvider(c.subagent_provider ?? '')
          setImageGen(c.image_generation ?? { provider: 'sdcpp', api_base: '' })
          // One authoritative map (#588 fault A follow-up): saved per-model
          // steps land in the one structure the editor edits and Save ships.
          setCompMap(
            Object.fromEntries(
              Object.keys(c.model_steps ?? {}).map(
                (m) =>
                  [
                    m,
                    {
                      steps: typeof (c as unknown as { model_steps?: Record<string, number> }).model_steps?.[m] === 'number'
                        ? (c as unknown as { model_steps?: Record<string, number> }).model_steps![m]
                        : undefined,
                    },
                  ] as const,
              ),
            ),
          )
          setUiScale(quantizeUiScale(Number(c.ui_scale) || 1.0))
          scaleSavedRef.current = quantizeUiScale(Number(c.ui_scale) || 1.0)
          // Global step budget: '' when unset (default applies).
          setMaxStepsDraft(
            typeof c.max_steps === 'number' ? c.max_steps : '',
          )
          const v = c.voice
          setVoiceDraft({
            engine: v?.engine === 'cloud' ? 'cloud' : 'local',
            cloud_endpoint: v?.cloud_endpoint ?? '',
            cloud_key: '',
            cloud_key_saved: v?.cloud_api_key === 'set',
            cloud_model: v?.cloud_model || '',
            ptt_hotkey: v?.ptt_hotkey ?? '',
          })
          setTtsDraft({
            voice: v?.tts_voice || 'af_heart',
            speed: v?.tts_speed ?? 1.0,
            say_emissions: v?.say_emissions !== false,
            say_in_chat: v?.say_in_chat === true,
            say_persona: v?.say_persona ?? 'neutral',
            engine: v?.tts_engine === 'remote' ? 'remote' : 'local',
            endpoint: v?.tts_endpoint ?? '',
            key: '',
            key_saved: v?.tts_api_key === 'set',
            model: v?.tts_model || 'kokoro',
            remote_api: v?.tts_remote_api === 'moss' ? 'moss' : 'openai',
            moss_lang: v?.tts_moss_lang || 'en',
            moss_ref: v?.tts_moss_ref || '',
            sounds_enabled: v?.sounds_enabled !== false,
          })
          // The MOSS "voice" is the ref clip; keep the saved voice aligned
          // so the narration path cannot send a stale/unknown ref name.
          if (v?.tts_remote_api === 'moss') setTtsDraft((d) => ({ ...d, voice: v?.tts_moss_ref || '' }))
          setSoundsUi(v?.sounds_enabled !== false)
          // Passphrase is stored plaintext by design (like provider keys),
          // so Settings can show and edit it directly.
          setRemoteDraft({
            hosting_enabled: c.remote?.hosting_enabled ?? true,
            passphrase: c.remote?.passphrase ?? '',
            display_name: c.remote?.display_name ?? '',
          })
          setLoaded(true)
          setErr(null)
          return
        } catch (e) {
          if (attempt === 3) {
            setErr(
              `Could not load settings: ${(e as Error).message}. Save is disabled so your saved providers cannot be wiped by accident.`,
            )
          } else {
            await new Promise((r) => setTimeout(r, 800 * (attempt + 1)))
          }
        }
      }
    }
    void loadConfig()
    getProviders().then(setPresets).catch(() => {})
    // Model catalogs for the per-provider model dropdowns (Settings editors).
    listAvailableModels()
      .then((r) => {
        const cats: Record<string, string[]> = {}
        for (const [n, pm] of Object.entries(r.providers)) cats[n] = pm.models ?? []
        setProviderModels(cats)
      })
      .catch(() => {})
    transcribeStatus()
      .then((s) => {
        setVoiceLocalReady(s.local_available)
        setVoiceLocalModel(s.local_model)
      })
      .catch(() => {})
    ttsStatus()
      .then((s) => {
        // The download block tracks the LOCAL model; whether the ACTIVE
        // (possibly remote) engine can speak is the status endpoint's job.
        setTtsModelReady(s.model_available)
        setTtsDownloading(s.downloading)
        setKokoroShaping(s.kokoro !== false)
        if (s.tts_voice) setTtsDraft((d) => ({ ...d, voice: s.tts_voice }))
      })
      .catch(() => {})
  }, [])

  // Voice discovery (#231): re-probe (debounced) when the remote drafts
  // change while the remote engine is selected — including first paint,
  // where the drafts are the saved settings. The key draft participates so
  // a first-time setup can discover before its first Save. Per-endpoint
  // cache keeps re-renders from re-probing; failures leave the cache
  // untouched (a stale list beats no list).
  useEffect(() => {
    if (ttsDraft.engine !== 'remote') return
    const endpoint = ttsDraft.endpoint.trim()
    if (!endpoint) {
      setRemoteVoiceList([])
      setRemoteModelList([])
      return
    }
    let cancelled = false
    setRemoteProbing(true)
    const t = setTimeout(() => {
      ttsVoices(endpoint, ttsDraft.key, ttsDraft.remote_api)
        .then(({ voices, models }) => {
          if (!cancelled) {
            setRemoteVoiceList(voices)
            setRemoteModelList(models)
          }
        })
        .catch(() => {})
        .finally(() => {
          if (!cancelled) setRemoteProbing(false)
        })
    }, 400)
    return () => {
      cancelled = true
      clearTimeout(t)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ttsDraft.engine, ttsDraft.endpoint, ttsDraft.key, ttsDraft.remote_api])

  const patchProvider = (name: string, patch: Partial<{ api_base: string; model: string; apiKeyInput: string; staticSystemPrompt: boolean }>) =>
    setProviders((ps) => ({ ...ps, [name]: { ...ps[name], ...patch } }))

  // Per-provider editor hydration: when a provider is expanded, derive its
  // entry list (saved compMap entries belonging to this provider + its
  // default model + session additions) and resolve detected context
  // windows. The compMap IS the draft — no seeding of overlay copies — so
  // untouched rows ship nothing and edits land in exactly one place.
  useEffect(() => {
    if (!expanded) return
    const name = expanded
    // Saved entries are the source of truth (#588 fault A): every
    // compMap id whose family base belongs to THIS provider seeds an
    // editor entry here, so a chat running any of those ids can see (and
    // edit) its entry without the default-model keyhole. The provider's
    // current default model stays listed even when it has no entry (the
    // auto-fallback case, shown as such). A saved entry belongs to THIS
    // provider when its family base matches the default model's OR any
    // catalog model's (router-slot prefixes rotate, so the entry the
    // default-model keyhole once saved may sit under a prefix the
    // catalog no longer lists verbatim).
    const entryModels = providerEntryModels(
      Object.keys(compMap),
      providers[name]?.model,
      providerModels[name] ?? [],
    )
    // Derived entries ∪ session additions, minus session removals:
    // removals must survive re-derivation (the pre-rebuild bug — derived
    // rows resurrected on every reopen).
    setProvEntryModels((s) => {
      const removed = new Set(removedEntries[name] ?? [])
      return {
        ...s,
        [name]: [...new Set([...entryModels, ...(s[name] ?? [])])].filter((m) => !removed.has(m)),
      }
    })
    for (const model of entryModels) {
      if (removedEntries[name]?.includes(model)) continue
      const detected = detectedWindows[model]
      if (detected === undefined) {
        getResolvedContextWindow(model)
          .then((r) => setDetectedWindows((d) => ({ ...d, [model]: r.context_window })))
          .catch(() => setDetectedWindows((d) => ({ ...d, [model]: null })))
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded, providerModels])

  // Live hotkey capture: the next non-modifier keydown becomes the
  // accelerator. Capture-phase listener so Esc cancels the capture instead
  // of closing Settings.
  useEffect(() => {
    if (!capturingHotkey) return
    const onKey = (e: KeyboardEvent) => {
      e.preventDefault()
      e.stopPropagation()
      const key = e.key
      if (key === 'Escape') {
        setCapturingHotkey(false)
        return
      }
      if (['Control', 'Shift', 'Alt', 'Meta'].includes(key)) return // modifier alone
      const parts: string[] = []
      if (e.ctrlKey) parts.push('Ctrl')
      if (e.altKey) parts.push('Alt')
      if (e.shiftKey) parts.push('Shift')
      if (e.metaKey) parts.push('Super')
      let main: string | null = null
      if (/^[a-z0-9]$/i.test(key)) main = key.toUpperCase()
      else if (/^F\d{1,2}$/.test(key)) main = key
      else if (key === ' ') main = 'Space'
      else if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(key)) main = key
      else if (/^[`\-=[\];'",./\\]$/.test(key)) main = key.toUpperCase()
      if (!main) return // unrepresentable key — wait for another
      parts.push(main)
      setVoiceDraft((d) => ({ ...d, ptt_hotkey: parts.join('+') }))
      setCapturingHotkey(false)
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [capturingHotkey])

  const applyPreset = (target: string, presetName: string) => {
    const p = presets[presetName]
    if (!p) return
    patchProvider(target, { api_base: p.api_base })
  }

  const addProvider = (name: string, fromPreset?: string) => {
    const key = name.trim()
    if (!key || providers[key]) return
    const p = fromPreset ? presets[fromPreset] : undefined
    setProviders((ps) => ({
      ...ps,
      [key]: {
        api_base: p?.api_base ?? '',
        model: p?.model ?? '',
        apiKeyInput: '',
        savedKey: false,
        staticSystemPrompt: true, // unconditional (issue #390)
      },
    }))
    setNewName('')
  }

  const removeProvider = (name: string) => {
    setProviders((ps) => {
      const next = { ...ps }
      delete next[name]
      return next
    })
    if (expanded === name) setExpanded(null)
  }

  // Alphabetical order — no more active-provider concept in Settings.
  const providerOrder = (Object.keys(providers) as string[]).sort((a, b) =>
    a.localeCompare(b),
  )

  const save = async () => {
    setSaving(true)
    setErr(null)
    try {
      // Send only providers that still exist; blank key fields keep saved keys
      const out: Record<string, { api_base: string; model: string; api_key?: string; max_steps?: number; static_system_prompt?: boolean }> = {}
      for (const [name, p] of Object.entries(providers)) {
        out[name] = {
          api_base: p.api_base,
          model: p.model,
          static_system_prompt: p.staticSystemPrompt === true,
          ...(p.apiKeyInput ? { api_key: p.apiKeyInput } : {}),
        }
      }
      // Per-model agent settings (issue #111): one authoritative map —
      // steps ship under model_steps. The map ships AS-IS: a removed row
      // ships absent, an edited value ships edited — no overlay resurrection.
      const outSteps: Record<string, number> = {}
      for (const [model, v] of Object.entries(compMap)) {
        if (typeof v.steps === 'number') outSteps[model] = v.steps
      }
      await updateConfig({
        providers: out,
        subagent_provider: subagentProvider,
        model_steps: outSteps,
        max_steps: maxStepsDraft === '' ? undefined : maxStepsDraft,
        ui_scale: uiScale,
        voice: {
          engine: voiceDraft.engine,
          cloud_endpoint: voiceDraft.cloud_endpoint,
          // Typed key replaces; empty/kept field is dropped server-side so
          // the saved key survives.
          ...(voiceDraft.cloud_key ? { cloud_api_key: voiceDraft.cloud_key } : {}),
          cloud_model: voiceDraft.cloud_model,
          ptt_hotkey: voiceDraft.ptt_hotkey,
          tts_voice: ttsDraft.voice,
          tts_speed: ttsDraft.speed,
          say_emissions: ttsDraft.say_emissions,
          say_in_chat: ttsDraft.say_in_chat,
          say_persona: ttsDraft.say_persona,
          tts_engine: ttsDraft.engine,
          tts_endpoint: ttsDraft.endpoint,
          // Typed key replaces; empty/kept field is dropped server-side so
          // the saved key survives (same masking dance as the dictation key).
          ...(ttsDraft.key ? { tts_api_key: ttsDraft.key } : {}),
          tts_model: effectiveModel,
          tts_remote_api: ttsDraft.remote_api,
          tts_moss_lang: ttsDraft.moss_lang,
          tts_moss_ref: ttsDraft.moss_ref,
          sounds_enabled: ttsDraft.sounds_enabled,
        },
        remote: {
          hosting_enabled: remoteDraft.hosting_enabled,
          passphrase: remoteDraft.passphrase,
          display_name: remoteDraft.display_name,
        },
        image_generation: {
          provider: 'sdcpp',
          api_base: imageGen.api_base.trim(),
        },
      })
      // #451 (review): a saved voice change must reach the frontend speech
      // mirror immediately - the Settings and ChatPanel status probes run
      // only at mount, so without this the next narrations keep the old
      // shaping until an app restart.
      try {
        setKokoroShaping((await ttsStatus()).kokoro !== false)
      } catch {
        /* status probe failed: keep the current gate */
      }
      // Hot-swap the live registration in the Composer; it reports failure
      // (combo taken by another app) through the same reject toast system.
      window.dispatchEvent(new CustomEvent('ptt-hotkey-changed', { detail: voiceDraft.ptt_hotkey }))
      // Quantized (issue #133): the applied zoom must never carry subpixel
      // noise — App.tsx quantizes again on its side, this keeps the value
      // the settings UI round-trips clean at the source.
      window.dispatchEvent(new CustomEvent('ui-scale-changed', { detail: { scale: quantizeUiScale(uiScale) } }))
      // Save landed: the live zoom IS the persisted zoom now — a following
      // close must not "restore" the stale saved value (#171 return trip).
      scaleSavedRef.current = quantizeUiScale(uiScale)
      scaleDirtyRef.current = false
      // Provider/model changes can affect the defaults inherited by new chats;
      // refresh the rail's controls.
      useAgent.getState().refreshGlobals()
      // Issue #109: credentials may have changed — every useModelList()
      // consumer re-probes /api/models/available (and re-stamps the shared
      // probe clock, so a following hover won't double-probe), and latched
      // per-chat connection-error state (stale displays of turns that failed
      // on the OLD key) is revalidated: the banner drops, the sidebar red
      // pill clears. The backend re-reads config on every call, so nothing
      // else is stale.
      window.dispatchEvent(new CustomEvent('providers-changed'))
      // Revalidate latched per-chat connection errors (issue #109): they are
      // stale displays of turns that failed on the OLD credentials. Drop the
      // error text and the sidebar's red 'error' finish pill (which keys off
      // the latch, not a live probe); a genuinely still-broken provider
      // re-latches on the next turn with the fresh error.
      useAgent.setState((s) => ({
        errorByConv: Object.fromEntries(
          Object.keys(s.errorByConv).map((k) => [k, null]),
        ),
        finishedByConv: Object.fromEntries(
          Object.entries(s.finishedByConv).filter(([, v]) => v !== 'error'),
        ),
      }))
      setTimeout(onClose, 600)
    } catch (e) {
      setErr(String(e))
    } finally {
      setSaving(false)
    }
  }

  // Full-width page (issue #889): no floating overlay, no tabs. A left nav
  // rail lists the five groups; the active one scrolls in the column beside
  // it. This is the same left-rail language the app already uses, scaled up
  // to a page so it can grow past four categories without cramping.
  return (
    <div className="flex h-full w-full bg-[#1e1e1e] text-[#d4d4d4]">
      {/* Left nav rail: the five groups. Active item is the single blue
          voice in the room — Action Blue on human action. Clicking a group
          scrolls its content into view. */}
      <nav
        className="shrink-0 border-r border-zinc-800 bg-zinc-900/60 p-3"
        aria-label="Settings sections"
      >
        <div className="flex flex-col gap-0.5">
          {navGroups.map((g) => (
            <button
              key={g.id}
              type="button"
              onClick={() => {
                setActiveSection(g.id)
                document.getElementById(`settings-section-${g.id}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
              }}
              aria-current={activeSection === g.id}
              className={`flex items-center gap-3 rounded px-3 py-2 text-left text-sm transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-blue-500 ${
                activeSection === g.id
                  ? 'bg-blue-600/15 text-zinc-100'
                  : 'text-zinc-500 hover:bg-zinc-800 hover:text-zinc-300'
              }`}
            >
              <span
                className="h-2 w-2 shrink-0 rounded-sm"
                style={{ backgroundColor: g.color }}
                aria-hidden="true"
              />
              <span className="font-mono text-[11px] uppercase tracking-[0.08em]">{g.label}</span>
            </button>
          ))}
        </div>
      </nav>

      {/* Content column: the five groups stacked, each scrolling into view
          when its nav item is chosen. The footer (Save/Cancel) is pinned to
          the bottom so it never scrolls away — same as the modal's footer. */}
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="mx-auto max-w-3xl px-8 py-6">
            {/* providers: collapsed rows; fields behind one open row */}
            {activeSection === 'connections' && (
              <div id="settings-section-connections" className="space-y-6">
              <ImageGenSettingsCard imageGen={imageGen} onChange={setImageGen} />
              <SettingsCard title="Providers" className="col-span-4">
              {providerOrder.length === 0 && (
                <p className="text-[11px] text-zinc-600">
                  No providers yet — add one below to start using the agent.
                </p>
              )}
              <div className="space-y-1.5">
                {providerOrder.map((name) => {
                  const p = providers[name]
                  const isOpen = expanded === name
                  const summary = p.savedKey
                    ? 'key saved'
                    : p.apiKeyInput
                      ? 'key entered'
                      : 'no key'
                  return (
                    <div
                      key={name}
                      className={`rounded ${isOpen ? 'bg-white/5 border border-white/10' : ''}`}
                    >
                      <div className="flex items-center gap-2.5 px-2.5 py-2">
                        <button
                          type="button"
                          className="flex min-w-0 flex-1 items-center gap-2 text-left"
                          onClick={() => setExpanded(isOpen ? null : name)}
                          aria-expanded={isOpen}
                          aria-label={`Toggle ${name} settings`}
                        >
                          <span className="truncate font-mono text-xs text-zinc-200">
                            {name}
                          </span>
                          {!isOpen && (
                            <span className="truncate font-mono text-[10px] text-zinc-600">{summary}</span>
                          )}
                          <span className="ml-auto shrink-0 text-[10px] text-zinc-500">
                            {isOpen ? '▾' : '▸'}
                          </span>
                        </button>
                      </div>
                      {isOpen && (
                        <div className="p-2.5">
                          <div className="mb-1.5 flex gap-1.5">
                            <input
                              className={`${settingsInputCls} min-w-0 flex-1`}
                              value={p.api_base}
                              onChange={(e) => patchProvider(name, { api_base: e.target.value })}
                              placeholder="https://api.openai.com/v1"
                              aria-label={`${name} API base URL`}
                            />
                            <select
                              className={`${settingsInputCls} w-36 shrink-0 px-1 text-[10px] text-zinc-300`}
                              value=""
                              onChange={(e) => applyPreset(name, e.target.value)}
                              aria-label={`Apply a preset to ${name}`}
                            >
                              <option value="">use preset…</option>
                              {Object.keys(presets).map((preset) => (
                                <option key={preset} value={preset}>
                                  {preset}
                                </option>
                              ))}
                            </select>
                          </div>
                          <input
                            type="password"
                            className={`${settingsInputCls} w-full`}
                            placeholder={p.savedKey ? 'key saved' : 'sk-... (optional for local)'}
                            value={p.apiKeyInput}
                            onChange={(e) => patchProvider(name, { apiKeyInput: e.target.value })}
                            aria-label={`${name} API key`}
                          />
                          {/* Static system prompt is now unconditional for all providers (issue #390). */}
                          {/* Per-provider agent & context: one entry per
                              configured model, each with its own max steps
                              (issue #111). */}
                          <AgentContextPerProvider
                            name={name}
                            models={providerModels[name] ?? []}
                            entries={(provEntryModels[name] ?? []).filter((m) => m in compMap).map((m) => ({
                              model: m,
                              steps: compMap[m].steps ?? '',
                              onSteps: (v: number | '') =>
                                setCompMap((s) => {
                                  const next = { ...s }
                                  if (v === '') {
                                    // Blank steps = "default applies": the row
                                    // vanishes (absence is deletion).
                                    delete next[m]
                                  } else {
                                    next[m] = { ...next[m], steps: v }
                                  }
                                  return next
                                }),
                              ctxAuto: detectedWindows[m] ?? null,
                            }))}
                            onAddModel={(id) => {
                              // A new entry: a row in the editor. The add PERSISTS
                              // on Save once a value is entered (pre-rebuild,
                              // fresh rows were gated out of the save payload by
                              // a stale overlay map).
                              setProvEntryModels((s) => ({
                                ...s,
                                [name]: (s[name] ?? []).includes(id) ? (s[name] ?? []) : [...(s[name] ?? []), id],
                              }))
                              setRemovedEntries((s) => ({
                                ...s,
                                [name]: (s[name] ?? []).filter((m) => m !== id),
                              }))
                            }}
                            onRemoveModel={(id) => {
                              // Removal = absence (in the entry list and in the
                              // map Save ships). The session-removals memory keeps
                              // re-derivation from resurrecting the row on reopen.
                              setProvEntryModels((s) => ({
                                ...s,
                                [name]: (s[name] ?? []).filter((m) => m !== id),
                              }))
                              setRemovedEntries((s) => ({
                                ...s,
                                [name]: [...new Set([...(s[name] ?? []), id])],
                              }))
                              setCompMap((s) => {
                                if (!(id in s)) return s
                                const next = { ...s }
                                delete next[id]
                                return next
                              })
                            }}
                            maxStepsDefault={MAX_STEPS_DEFAULT}
                            inputCls={settingsInputCls}
                          />
                          <div className="mt-2 flex justify-end">
                            <button
                              type="button"
                              className="text-[10px] text-red-400 hover:text-red-300"
                              onClick={() => setRemoveTarget(name)}
                            >
                              remove provider
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>

              {/* add a provider: preset templates or a custom OpenAI-compatible URL */}
              <div className="mt-2.5 flex gap-1.5">
                <input
                  className={`${settingsInputCls} min-w-0 flex-1`}
                  placeholder="new provider name (or 'custom')"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  aria-label="New provider name"
                />
                <button
                  type="button"
                  className="shrink-0 rounded   px-2 text-[11px] text-zinc-300 hover:bg-zinc-800"
                  onClick={() => addProvider(newName)}
                >
                  + custom
                </button>
              </div>
              <div className="mt-1.5 flex flex-wrap gap-1">
                {Object.keys(presets).map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    className="rounded   px-2 py-1 font-mono text-[10px] text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
                    onClick={() => addProvider(providers[preset] ? `${preset}-2` : preset, preset)}
                  >
                    + {preset}
                  </button>
                ))}
              </div>
            </SettingsCard>

            {/* Sub-agent routing (#383): where spawn_agent children chat.
                '' = sub-agent: auto (inherit the parent's model); a picked
                value is a complete "provider::model" scope. Discovery comes
                from the same grouped /models probe the chat pickers use. */}
            <SettingsCard title="Sub-agent routing" className="col-span-4">
              <div className="flex items-center gap-2">
                <select
                  className={`${settingsInputCls} w-64 shrink-0 truncate px-1 font-mono text-[11px] text-zinc-300`}
                  value={subagentProvider}
                  onChange={(e) => setSubagentProvider(e.target.value)}
                  aria-label="Sub-agent model"
                  title={subagentProvider || 'Sub-agents inherit the parent chat model'}
                >
                  <option value="">{SUBAGENT_AUTO_LABEL}</option>
                  <ModelOptions byProvider={subagentByProvider} value={subagentProvider} />
                </select>
              </div>
              <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
                Model for sub-agents (spawn_agent) across all chats. Auto runs them
                on the parent conversation's own model. A per-chat override in the
                chat's model bar beats this; a scope naming a provider that is down
                or removed fails that spawn with an error.
              </p>
            </SettingsCard>
              </div>
            )}
            {activeSection === 'voice' && (
              <div id="settings-section-voice" className="space-y-6">
                <SettingsCard title="Voice dictation" className="w-full">
              <div className="mb-2.5 flex gap-1.5" role="radiogroup" aria-label="Transcription engine">
                {(['local', 'cloud'] as const).map((engine) => (
                  <button
                    key={engine}
                    type="button"
                    role="radio"
                    aria-checked={voiceDraft.engine === engine}
                    className={`flex-1 rounded   px-2 py-1.5 font-mono text-xs ${
                      voiceDraft.engine === engine
                        ? 'border-blue-600 bg-blue-600/15 text-zinc-100'
                        : ' text-zinc-400 hover:bg-zinc-800'
                    }`}
                    onClick={() => setVoiceDraft({ ...voiceDraft, engine })}
                  >
                    {engine === 'local' ? 'local whisper' : 'cloud (BYOK)'}
                  </button>
                ))}
              </div>
              {voiceDraft.engine === 'local' ? (
                <p className="text-[10px] leading-relaxed text-zinc-600">
                  {voiceLocalReady ? (
                    <>
                      On-device engine ready — model{' '}
                      <span className="font-mono text-zinc-500">{voiceLocalModel}</span>. Audio never
                      leaves this machine.
                    </>
                  ) : (
                    <>
                      No local whisper engine found (packaged installs bundle one; this looks like a
                      dev run). Use cloud, or place a whisper.cpp CLI + ggml model under backend/.
                    </>
                  )}
                </p>
              ) : (
                <div className="space-y-1.5">
                  <input
                    className={`${settingsInputCls} w-full`}
                    value={voiceDraft.cloud_endpoint}
                    onChange={(e) => setVoiceDraft({ ...voiceDraft, cloud_endpoint: e.target.value })}
                    placeholder="https://api.openai.com/v1  or  http://192.168.1.10:8080/inference"
                    aria-label="Cloud transcription endpoint"
                  />
                  <div className="flex gap-1.5">
                    <input
                      type="password"
                      className={`${settingsInputCls} min-w-0 flex-1`}
                      value={voiceDraft.cloud_key}
                      onChange={(e) => setVoiceDraft({ ...voiceDraft, cloud_key: e.target.value })}
                      placeholder={voiceDraft.cloud_key_saved ? 'key saved (optional)' : 'API key (optional)'}
                      aria-label="Cloud transcription API key"
                    />
                    <input
                      className={`${settingsInputCls} w-28 shrink-0`}
                      value={voiceDraft.cloud_model}
                      onChange={(e) => setVoiceDraft({ ...voiceDraft, cloud_model: e.target.value })}
                      placeholder="model (optional)"
                      aria-label="Cloud transcription model"
                    />
                  </div>
                  <p className="text-[10px] leading-relaxed text-zinc-600">
                    OpenAI-compatible /audio/transcriptions endpoint (base URL is fine) or a
                    whisper.cpp server /inference URL. Key and model are optional. Recordings are
                    sent to that server.
                  </p>
                </div>
              )}

              <div className="mt-2.5   pt-2.5">
                <div className="mb-1.5 flex items-center gap-1.5">
                  <span className="text-[10px] text-zinc-500">Push-to-talk</span>
                  <button
                    type="button"
                    className={`shrink-0 rounded   px-2 py-1 font-mono text-xs ${
                      capturingHotkey
                        ? 'border-blue-600 bg-blue-950/40 text-blue-200'
                        : ' text-zinc-400 hover:bg-zinc-800'
                    }`}
                    onClick={() => setCapturingHotkey(true)}
                    aria-label="Record push-to-talk hotkey"
                  >
                    {capturingHotkey ? 'press keys…' : voiceDraft.ptt_hotkey || 'set hotkey'}
                  </button>
                  <button
                    type="button"
                    className="rounded   px-2 py-1 text-xs text-zinc-500 hover:bg-zinc-800"
                    onClick={() => setVoiceDraft((d) => ({ ...d, ptt_hotkey: '' }))}
                    aria-label="Disable push-to-talk hotkey"
                  >
                    off
                  </button>
                </div>
                <p className="text-[10px] leading-relaxed text-zinc-600">
                  Hold the key to record, release to transcribe and send — works system-wide, even
                  when YAAH is in the background. Pressing it stops a running turn first; with a
                  question card up, the transcript answers it. Esc cancels capture; "off" disables.
                </p>
              </div>
            </SettingsCard>

            <SettingsCard title="Notification sounds" className="col-span-2">
              <label className="flex items-center gap-2 text-xs text-zinc-300">
                <input
                  type="checkbox"
                  className="accent-blue-600"
                  checked={ttsDraft.sounds_enabled}
                  onChange={(e) => {
                    setSoundsEnabled(e.target.checked)
                    setTtsDraft({ ...ttsDraft, sounds_enabled: e.target.checked })
                  }}
                />
                Chime when a run finishes and when a question needs an answer
              </label>
              <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
                Run-finished chimes for every chat, background ones included. The
                question chime only plays while the window is unfocused — when
                focused, the card itself is the signal.
              </p>
            </SettingsCard>
              </div>
            )}
            {activeSection === 'read-aloud' && (
              <div id="settings-section-read-aloud" className="space-y-6">
            <SaySettingsCard
              sayEmissions={ttsDraft.say_emissions}
              sayInChat={ttsDraft.say_in_chat}
              sayPersona={ttsDraft.say_persona}
              onSayEmissions={(v) => setTtsDraft({ ...ttsDraft, say_emissions: v })}
              onSayInChat={(v) => setTtsDraft({ ...ttsDraft, say_in_chat: v })}
              onSayPersona={(v) => setTtsDraft({ ...ttsDraft, say_persona: v })}
            />

            <SettingsCard title="Read aloud" className="w-full">
              <div className="mb-2.5 flex gap-1.5" role="radiogroup" aria-label="Narration engine">
                {(['local', 'remote'] as const).map((engine) => (
                  <button
                    key={engine}
                    type="button"
                    role="radio"
                    aria-checked={ttsDraft.engine === engine}
                    className={`flex-1 rounded   px-2 py-1.5 font-mono text-xs ${
                      ttsDraft.engine === engine
                        ? 'border-blue-600 bg-blue-600/15 text-zinc-100'
                        : ' text-zinc-400 hover:bg-zinc-800'
                    }`}
                    onClick={() => setTtsDraft({ ...ttsDraft, engine })}
                  >
                    {engine === 'local' ? 'local (on-device)' : 'remote (OpenAI-compatible)'}
                  </button>
                ))}
              </div>
              {ttsDraft.engine === 'remote' && (
                <div className="mb-2.5 space-y-1.5">
                  <div className="flex gap-1.5" role="radiogroup" aria-label="Remote narration dialect">
                    {(['openai', 'moss'] as const).map((api) => (
                      <button
                        key={api}
                        type="button"
                        role="radio"
                        aria-checked={ttsDraft.remote_api === api}
                        className={`flex-1 rounded px-2 py-1 font-mono text-xs ${
                          ttsDraft.remote_api === api
                            ? 'border-blue-600 bg-blue-600/15 text-zinc-100'
                            : 'text-zinc-400 hover:bg-zinc-800'
                        }`}
                        onClick={() => setTtsDraft({ ...ttsDraft, remote_api: api })}
                      >
                        {api === 'openai' ? 'OpenAI-compatible' : 'MOSS'}
                      </button>
                    ))}
                  </div>
                  <input
                    className={`${settingsInputCls} w-full`}
                    value={ttsDraft.endpoint}
                    onChange={(e) => setTtsDraft({ ...ttsDraft, endpoint: e.target.value })}
                    placeholder={ttsDraft.remote_api === 'moss' ? 'http://herp.local' : 'http://herp.local:8081  or  https://api.openai.com'}
                    aria-label="Remote narration endpoint"
                  />
                  {ttsDraft.remote_api === 'openai' && (
                    <div className="flex gap-1.5">
                      <input
                        type="password"
                        className={`${settingsInputCls} min-w-0 flex-1`}
                        value={ttsDraft.key}
                        onChange={(e) => setTtsDraft({ ...ttsDraft, key: e.target.value })}
                        placeholder={ttsDraft.key_saved ? 'key saved (optional)' : 'API key (optional)'}
                        aria-label="Remote narration API key"
                      />
                      <RemoteModelField
                        modelDraft={ttsDraft.model}
                        models={remoteModelList}
                        probing={remoteProbing}
                        onChange={(v) => setTtsDraft({ ...ttsDraft, model: v })}
                      />
                    </div>
                  )}
                  {ttsDraft.remote_api === 'moss' && (
                    <div className="flex gap-1.5">
                      <select
                        className={`${settingsInputCls} w-full`}
                        value={ttsDraft.moss_lang}
                        onChange={(e) => setTtsDraft({ ...ttsDraft, moss_lang: e.target.value })}
                        aria-label="MOSS language"
                      >
                        {[
                          ['en', 'English'],
                          ['zh', 'Chinese'],
                          ['nl', 'Dutch'],
                          ['fr', 'French'],
                          ['de', 'German'],
                          ['it', 'Italian'],
                          ['es', 'Spanish'],
                          ['pt', 'Portuguese'],
                          ['sv', 'Swedish'],
                          ['da', 'Danish'],
                        ].map(([code, label]) => (
                          <option key={code} value={code}>{label}</option>
                        ))}
                      </select>
                      <RemoteVoiceField
                        voiceDraft={ttsDraft.moss_ref}
                        voices={remoteVoiceList}
                        probing={remoteProbing}
                        onChange={(v) => {
                          setTtsDraft((d) => ({ ...d, moss_ref: v }))
                          setTtsDraft((d) => ({ ...d, voice: v }))
                        }}
                      />
                    </div>
                  )}
                  <p className="text-[10px] leading-relaxed text-zinc-600">
                    {ttsDraft.remote_api === 'moss'
                      ? 'MOSS job API — the base URL is used as-is, with /api/moss paths appended. The voice picker lists reference clips from the server; an empty value is reference-less.'
                      : 'Standard OpenAI-compatible /v1/audio/speech endpoint — a base URL is fine (the path is appended). Sentence chunks are sent to that server; the key goes there and nowhere else. Voices (/voices) and models (/v1/models) are probed from the drafts above; CPU-served models can take minutes per chunk, so the first test may be slow.'}
                  </p>

                </div>
              )}
              {!ttsModelReady && ttsDraft.engine === 'local' ? (
                <div>
                  <p className="mb-1.5 text-[10px] leading-relaxed text-zinc-600">
                    The agent can read its responses aloud with an on-device voice (Kokoro —
                    nothing leaves this machine). One-time download:
                  </p>
                  {ttsDownloading ? (
                    <div className="rounded   bg-zinc-800/40 px-2 py-1.5">
                      <div className="mb-1 flex justify-between font-mono text-[10px] text-zinc-400">
                        <span>downloading voice model…</span>
                        <span>{ttsDlPct !== null ? `${ttsDlPct}%` : ''}</span>
                      </div>
                      <div className="h-1 overflow-hidden rounded bg-zinc-700">
                        <div
                          className="h-full bg-blue-500 transition-all"
                          style={{ width: `${ttsDlPct ?? 0}%` }}
                        />
                      </div>
                    </div>
                  ) : (
                    <button
                      type="button"
                      className="rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
                      onClick={() => {
                        setTtsDownloading(true)
                        setTtsDlErr(null)
                        ttsDownload((p) => {
                          if (p.stage === 'download' && p.total) {
                            setTtsDlPct(Math.round(((p.received ?? 0) / p.total) * 100))
                          } else if (p.stage === 'extract') {
                            setTtsDlPct(null)
                          } else if (p.stage === 'done') {
                            setTtsModelReady(true)
                            setTtsDownloading(false)
                            useTts.getState().setReady(true) // un-hide the header toggle
                          } else if (p.stage === 'error') {
                            setTtsDownloading(false)
                            setTtsDlErr(p.detail || 'download failed')
                          }
                        })
                          .then(() => setTtsDownloading(false))
                          .catch((e) => {
                            setTtsDownloading(false)
                            setTtsDlErr(errorMessage(e))
                          })
                      }}
                    >
                      Download voice model (~126 MB)
                    </button>
                  )}
                  {ttsDlErr && <p className="mt-1 text-[10px] text-red-400">{ttsDlErr}</p>}
                </div>
              ) : (
                <div className="space-y-1.5">
                  <div className="flex gap-1.5">
                    {ttsDraft.engine === 'local' ? (
                    <select
                      className={`${settingsInputCls} w-full`}
                      value={ttsDraft.voice}
                      onChange={(e) => setTtsDraft({ ...ttsDraft, voice: e.target.value })}
                      aria-label="Read-aloud voice"
                    >
                      <optgroup label="American English — female">
                        {['af_alloy', 'af_aoede', 'af_bella', 'af_heart', 'af_jessica', 'af_kore', 'af_nicole', 'af_nova', 'af_river', 'af_sarah', 'af_sky'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                      <optgroup label="American English — male">
                        {['am_adam', 'am_echo', 'am_eric', 'am_fenrir', 'am_liam', 'am_michael', 'am_onyx', 'am_puck', 'am_santa'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                      <optgroup label="British English — female">
                        {['bf_alice', 'bf_emma', 'bf_isabella', 'bf_lily'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                      <optgroup label="British English — male">
                        {['bm_daniel', 'bm_fable', 'bm_george', 'bm_lewis'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                    </select>
                    ) : null}
                    {ttsDraft.engine === 'remote' && ttsDraft.remote_api === 'openai' && (
                      <RemoteVoiceField
                        voiceDraft={ttsDraft.voice}
                        voices={remoteVoiceList}
                        probing={remoteProbing}
                        onChange={(v) => setTtsDraft((d) => ({ ...d, voice: v }))}
                      />
                    )}
                    <button
                      type="button"
                      className="shrink-0 rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
                      title="Preview this voice"
                      aria-label="Preview voice"
                      onClick={() => previewVoice(ttsDraft.voice, ttsDraft.speed)}
                    >
                      ▶
                    </button>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="shrink-0 text-[10px] text-zinc-500">speed</span>
                    <input
                      type="range"
                      min="0.5"
                      max="2"
                      step="0.05"
                      value={ttsDraft.speed}
                      onChange={(e) => setTtsDraft((d) => ({ ...d, speed: Number(e.target.value) }))}
                      className="flex-1 accent-blue-500"
                      aria-label="Speaking rate"
                    />
                    <span className="w-10 shrink-0 text-right font-mono text-[10px] text-zinc-400">
                      {ttsDraft.speed.toFixed(2)}×
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      className="shrink-0 rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
                      disabled={ttsTestState === 'busy'}
                      onClick={async () => {
                        setTtsTestState('busy')
                        setTtsTestResult(null)
                        setTtsTestOk(false)
                        try {
                          await ttsTest(
                            ttsDraft.voice,
                            ttsDraft.speed,
                            ttsDraft.engine,
                            effectiveModel,
                          )
                          setTtsTestResult('ok — synthesis worked')
                          setTtsTestOk(true)
                        } catch (e) {
                          const err = e as Error & { status?: number }
                          setTtsTestResult(err.message ?? String(err))
                          setTtsTestOk(err.status === undefined)
                        } finally {
                          setTtsTestState('idle')
                        }
                      }}
                      aria-label="Test narration"
                    >
                      {ttsTestState === 'busy' ? 'testing…' : 'Test'}
                    </button>
                    {ttsTestResult && (
                      <span
                        className={`min-w-0 flex-1 break-words font-mono text-[10px] ${
                          ttsTestOk ? 'text-emerald-400' : 'text-red-400'
                        }`}
                      >
                        {ttsTestResult}
                      </span>
                    )}
                  </div>
                  <p className="text-[10px] leading-relaxed text-zinc-600">
                    Reads each finished response aloud (prose only — code is skipped). Toggle
                    anytime with the speaker button under the chat.{' '}
                    {ttsDraft.engine === 'local'
                      ? 'The voice model stays on this machine.'
                      : 'A failed chunk is skipped — the text stays visible.'}
                  </p>
                </div>
              )}
              {ttsUiError && (
                <p className="mt-2 text-[10px] text-red-400">Read-aloud error: {ttsUiError}</p>
              )}
            </SettingsCard>
              </div>
            )}

            {activeSection === 'system' && (
              <div id="settings-section-system" className="space-y-6">
                {!isWindowsPlatform() ? null : (
                  <SettingsCard title="Windows Sandbox" className="w-full">
                    <SandboxSettingsCard />
                  </SettingsCard>
                )}

                <SettingsCard title="Memory" className="col-span-2">
                  <MemoryToggle />
                </SettingsCard>

                <SettingsCard title="Remote hosting" className="col-span-2">
              <div className="space-y-1.5">
                <label className="flex items-center gap-2 text-xs text-zinc-300">
                  <input
                    type="checkbox"
                    className="accent-blue-600"
                    checked={remoteDraft.hosting_enabled}
                    onChange={(e) => setRemoteDraft({ ...remoteDraft, hosting_enabled: e.target.checked })}
                  />
                  Let other YAAH instances on this network use this machine
                </label>
                <div className="flex gap-1.5">
                  <input
                    className={`${settingsInputCls} min-w-0 flex-1`}
                    type="password"
                    value={remoteDraft.passphrase}
                    onChange={(e) => setRemoteDraft({ ...remoteDraft, passphrase: e.target.value })}
                    placeholder="passphrase (required to accept remote tools)"
                    aria-label="Hosting passphrase"
                  />
                  <input
                    className={`${settingsInputCls} w-32 shrink-0`}
                    value={remoteDraft.display_name}
                    onChange={(e) => setRemoteDraft({ ...remoteDraft, display_name: e.target.value })}
                    placeholder="display name (optional)"
                    aria-label="Host display name"
                  />
                </div>
                <p className="text-[10px] leading-relaxed text-zinc-600">
                  Workspace tools (shell, files, git) of a connected client run on this machine's
                  home directory — set a passphrase before accepting the firewall prompt. Other
                  devices appear next to the chatbox automatically.
                </p>
              </div>
            </SettingsCard>

            <SettingsCard title="Interface" className="col-span-4">
              {/* #171: live slider — each move previews immediately via the
                  ui-scale-changed event; Save persists (see save()). */}
              <InterfaceScaleCard
                scale={uiScale}
                // `saving` too (return trip #2): save() captures the scale at
                // click time — a mid-save drag would preview a value the
                // save-completion then overwrites, silently losing it.
                disabled={!loaded || saving}
                onChange={(s) => {
                  setUiScale(s)
                // preview dirties the live zoom; unmount restores the
                // last-saved value unless a Save lands first (#171)
                scaleDirtyRef.current = true
                  // Preview-while-dragging: App.tsx applies the quantized
                  // zoom on this event without waiting for Save.
                  window.dispatchEvent(new CustomEvent('ui-scale-changed', { detail: { scale: s } }))
                }}
              />
            </SettingsCard>

            {/* Global agent step budget (issue #838): the cap applied to
                every model without its own per-model entry. Per-model rows
                in the Providers editor override this; 0 = unlimited. */}
            <StepBudgetSettingsCard
              draft={maxStepsDraft}
              onChange={setMaxStepsDraft}
            />
              </div>
            )}

            {activeSection === 'agents' && (
              <div id="settings-section-agents" className="space-y-6">
            <SettingsCard title="Scheduled agents" className="w-full">
              <AgentsSettingsSection />
            </SettingsCard>
              <SettingsCard title="MCP tool servers" className="col-span-4">
              <McpSection />
            </SettingsCard>
            {/* Windows-only (#635): the Linux build omits the section. */}
            <BrowserControlSettingsCard />
              </div>
            )}
          </div>
        </div>

        {/* Pinned footer: errors and the save state never scroll away */}
        <div className="flex shrink-0 items-center justify-between gap-3   px-4 py-3">
          <div className="min-w-0 flex-1">
            {err && <p className="text-xs leading-relaxed text-red-400">{err}</p>}
          </div>
          <div className="flex shrink-0 gap-2">
            <button
              type="button"
              className="rounded   px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800"
              onClick={onClose}
            >
              Cancel
            </button>
            <button
              type="button"
              className="rounded bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-50"
              disabled={saving || !loaded}
              title={loaded ? undefined : 'Settings are still loading'}
              onClick={save}
            >
              {saving ? 'Saving…' : 'Save'}
            </button>
          </div>
        </div>
      </div>
      {removeTarget && (
        <ConfirmDialog
          title="Remove provider?"
          body={`"${removeTarget}" will be removed when you Save, and its saved API key will be deleted from config.json. You would need to re-enter the key to use it again.`}
          confirmLabel="Remove"
          onCancel={() => setRemoveTarget(null)}
          onConfirm={() => {
            removeProvider(removeTarget)
            setRemoveTarget(null)
          }}
        />
      )}
    </div>
  )
}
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

export function ContextChip({ info }: { info: { tokens: number; window: number | null; model: string | null; cost: number | null } | undefined }) {
  if (!info) return null
  // Cost display: authoritative billed amount from OpenRouter. Shows
  // nothing (no fake $0.00) when the provider doesn't report cost.
  const showCost = info.cost !== null && info.cost > 0
  return (
    <span
      className={`font-mono text-[10px] ${tokenCountColor(info.tokens)}`}
      // The "120k" figure below must stay in sync with DUMB_ZONE_TOKENS.
      title={[
        'Context size — the recommended max tracker.',
        'Starting a new chat is recommended before this passes ~120k: past that, model behavior degrades and token usage climbs.',
        showCost ? `Session cost: $${info.cost!.toFixed(4)}` : undefined,
      ].filter(Boolean).join('\n')}
    >
      {fmtTok(info.tokens)}
      {showCost && (
        <span className="ml-1 text-emerald-400">
          (${info.cost!.toFixed(4)})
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
    const nextEffort = modelReasoningEfforts(byProvider, newModel).includes(effort) ? effort : ''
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
      ? updateAgentModelEffort(owner.id, newModel, nextEffort)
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
      ? updateAgentModelEffort(owner.id, model, e)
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
    const keepDefaultEffort = modelReasoningEfforts(byProvider, m).includes(prevEffort)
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
      <div className="flex items-center gap-2">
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
          className="rounded   bg-zinc-800 px-1.5 py-0.5 text-[11px] text-zinc-200 focus:border-zinc-500 focus:outline-none disabled:opacity-50"
          value={effort}
          onChange={(e) => applyEffort(e.target.value)}
          onMouseEnter={maybeRefreshModelList}
          onFocus={maybeRefreshModelList}
          onMouseDown={onPickerOpen}
          onKeyDown={onPickerKeyDown}
          disabled={locked || saving || !modelSupportsReasoning(byProvider, model)}
          aria-label="Chat reasoning effort"
          title={`${EFFORT_HINT}${isAgentChat ? ' (writes through to the owning agent)' : DEFAULT_LOCKSTEP_HINT}`}
        >
          <EffortOptions efforts={modelReasoningEfforts(byProvider, model)} />
        </select>
          <span className="imp-marquee-wrap" aria-hidden="true">
            <span className={`imp-marquee ${effortOverflow ? 'imp-marquee--scroll' : ''}`}>
              {effort ? effort.charAt(0).toUpperCase() + effort.slice(1) : 'Default'}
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
/** Apply a context update, bumping the generation it belongs to. */
function applyContext(
  convId: number,
  tokens: number,
  window: number | null,
  model: string | null,
  cost: number | null,
  completionTokens?: number | null,
): void {
  bumpContextGen(convId)
  useAgent.getState().setContext(convId, tokens, window, model, cost, completionTokens)
}

export function ChatPanel() {  const conversationId = useAgent((s) => s.conversationId)
  // #564: the old inline selector ended in `?? []` — a fresh array identity
  // on every store check once no messages were cached for the key, which
  // useSyncExternalStore reads as "store changed" → infinite re-render →
  // "Maximum update depth exceeded" → the whole tree unmounted (the grey
  // window on any chat click). selectMessages returns a stable reference.
  const messages = useAgent(selectMessages)
  const status = useStatus()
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
  useEffect(() => {
    setGitInfo(null)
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
        if (c.context_tokens === null || c.context_tokens <= 0) return
        applyContext(conversationId, c.context_tokens, c.context_window, c.context_model, c.cost_spent ?? null)
      })
      .catch(() => {})
    // Git cluster readout: TTL-cached backend read (branch, dirty, counts,
    // hashes), re-polled every 2s while this session is on screen so
    // terminal activity reflects without any push channel.
    const tick = () => {
      getGitInfo(conversationId)
        .then((r) => {
          if (!cancelled) setGitInfo(r.info)
        })
        .catch(() => {})
    }
    tick()
    const poll = window.setInterval(tick, 2000)
    return () => {
      cancelled = true
      window.clearInterval(poll)
    }
  }, [conversationId])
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
  }, [streaming, lastAssistantId, lastAssistantContent, messages, ttsEnabled, ttsReady, beginNarration])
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
  }, [streaming, lastAssistantId, lastAssistantContent, messages, ttsEnabled, ttsReady, speakMessage])
  // ask_user appears → speak the question (options stay visual).
  const spokenQuestionRef = useRef<string | null>(null)
  useEffect(() => {
    if (pendingQuestion && ttsEnabled && ttsReady) {
      if (spokenQuestionRef.current !== pendingQuestion.callId) {
        spokenQuestionRef.current = pendingQuestion.callId
        speakQuestion(pendingQuestion.callId, pendingQuestion.question)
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
      if (hasChecklist) setShowGoalOverlay(true)
      return
    }
    // Same conversation as when we opened. Reopen on a checklist replacement
    // only if the user has not dismissed it; otherwise leave it dismissed.
    if (hasChecklist && !dismissedRef.current) {
      setShowGoalOverlay(true)
    }
  }, [todos, conversationId])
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
        onScroll={onTranscriptScroll}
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
        {/* #892: the inline goal card is gone — the goal surface is the
            floating GoalOverlay below, rendered once a checklist exists. The
            card and the overlay both drew the objective + checklist in the
            same chat, which was never the intent. */}
        {messages.map((m) => (
          <MessageView key={m.id} msg={m} live={m.id === liveId} />
        ))}
        {pendingQuestion && (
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
      {/* #855: floating multi-goal checklist overlay — the single goal surface
          in the local chat (#892). Renders once a checklist exists; dismissable;
          the live store keeps it in sync. */}
      {showGoalOverlay && todos && todos.length > 0 && (
        <GoalOverlay
          objective={objectiveText}
          summary={objectiveSummary}
          iteration={goalIterationCount(messages)}
          todos={todos}
          onClose={() => setShowGoalOverlay(false)}
        />
      )}
      {error && (
        <div className="  border-red-900 bg-red-950/60 px-4 py-2 text-xs text-red-300">
          {error}
        </div>
      )}
      {pendingQuestion && (
        <div className="  border-orange-800/60 px-4 pb-3 pt-3">
          {/* #113 + key: the question text itself lives in the transcript
              (above); only the answer affordances render here. key: each
              question mounts a FRESH card — without it React reuses the
              instance across consecutive questions and any stuck local
              state (submitting, custom text) wedges every later ask. */}
          <AskUserCard key={pendingQuestion.callId} pending={pendingQuestion} />
        </div>
      )}
      {pendingApproval && pendingApproval.convKey === (useAgent.getState().bufferKey()) && (
        <div className="  border-orange-800/60 px-4 pb-3 pt-3">
          <ApprovalCard key={pendingApproval.callId} approval={pendingApproval} />
        </div>
      )}
      {pendingPlanApproval && pendingPlanApproval.convKey === (useAgent.getState().bufferKey()) && (
        <div className="  border-sky-800/60 px-4 pb-3 pt-3">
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
              onClick={() => setShowGoalOverlay((o) => !o)}
              title="Show goal checklist"
              aria-label="Show goal checklist"
              className={`ml-2 rounded px-1.5 py-0.5 text-[10px] font-mono ${
                showGoalOverlay ? 'bg-zinc-800 text-zinc-200' : 'text-zinc-500 hover:text-zinc-300'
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
  const {
    conversationId,
    workspace,
    appendUserMessage,
    appendAssistantPlaceholder,
    appendTextDelta,
    setSay,
    startToolCall,
    appendToolOutput,
    finishToolCall,
    splitAtPlanApproval,
    appendTape,
    startSubAgent,
    subAgentTextDelta,
    subAgentToolStart,
    subAgentToolProgress,
    subAgentToolResult,
    appendSubAgentTelemetry,
    finishSubAgent,
    settleSubAgents,
    setStatus,
    setModelCall,
    setError,
    adoptDraft,
    setPendingQuestion,
    setPendingApproval,
    setPendingPlanApproval,

    appendRawMessage,
    setAbortController,
    removeMessage,
  } = useAgent()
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
  // Re-read the context endpoint and apply it only if no newer update
  // landed while the request was in flight.
  const refreshContext = (convId: number) => {
    const gen = bumpContextGen(convId)
    getContext(convId)
      .then((c) => {
        if (gen !== currentContextGen(convId)) return
        applyContext(convId, c.context_tokens ?? 0, c.context_window, c.context_model, c.cost_spent ?? null, c.completion_tokens_total)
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
  const handleStreamEvent = (bufKey: string, asstId: string, _throwOnError?: boolean) => {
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
    return (ev: AgentEvent) => {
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
      if (chunk) appendTape(bufKey, chunk)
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
      appendTape(bufKey, tapeChunkForEvent(ev) ?? '')
      if (ev.name === 'ask_user') {
        const a = (ev.args ?? {}) as {
          question?: string
          options?: Array<{ label: string; description?: string }>
        }
        setPendingQuestion({
          callId: ev.call_id ?? '',
          question: a.question ?? '',
          // #564: normalize the model-owned payload (see askOptions.ts).
          options: normalizeAskOptions(a.options),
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
          },
        }),
      })
    } else if (ev.type === 'tool_progress') {
      if (ev.chunk) {
        appendToolOutput(bufKey, curId, ev.call_id ?? '', ev.chunk)
        appendTape(bufKey, tapeChunkForEvent(ev) ?? '')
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
        appendTape(bufKey, tapeChunkForEvent(ev, elapsed) ?? '')
      }
      if (ev.name === 'ask_user') {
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
      appendTape(bufKey, `\n▸ spawned ${ev.agent_type ?? 'sub-agent'}    `)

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
      if (ev.title && Number.isInteger(convId) && convId > 0) {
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
      }
      setSteerFlag(bufKey, false)
      setQueueEcho(
        bufKey,
        echoes.filter((e) => e.id !== ev.id),
      )
    } else if (ev.type === 'queued_autosend') {
      // The run ended (naturally or on error) with messages still queued
      // (#7): the backend hands them back - fire them as fresh turns.
      pendingQueueAutosendRef.current[bufKey] = ev.items ?? []
    } else if (ev.type === 'model_call') {
      // Issue #43: a chat call is dispatched and nothing has come back yet.
      // The waiting readout is driven by streamAgentTurn's onModelCall hook;
      // this branch only keeps the status dot honest.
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
        if (known?.window) {
          applyContext(convId, ev.usage_tokens ?? 0, known.window, ev.model ?? known.model ?? null, cost)
        } else {
          // The tick's own values land first (generation-bumped, so any
          // in-flight refresh is superseded); the window is filled in by a
          // generation-fenced re-read. The tick's cost stays authoritative
          // over an older captured value, but a NEWER endpoint total wins
          // because this refresh only applies while its generation holds.
          applyContext(convId, ev.usage_tokens ?? 0, null, ev.model ?? null, cost)
          const gen = bumpContextGen(convId)
          getContext(convId)
            .then((c) => {
              if (gen !== currentContextGen(convId)) return
              applyContext(convId, ev.usage_tokens ?? 0, c.context_window, ev.model ?? c.context_model, c.cost_spent ?? cost)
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
      await streamAgentTurn(
        cid,
        displayText,
        dest,
        handleStreamEvent(bufKey, asstId),
        ac.signal,
        imageDataUrls,
        invokedSkills,
        false,
        (mc) => setModelCall(bufKey, mc),
        attachmentRecords,
      )
      // Stream done: a scheduled rAF may still hold buffered text — flush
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
    const asstId = appendAssistantPlaceholder(bufKey)
    const ac = new AbortController()
    setAbortController(bufKey, ac)
    try {
      setStatus(bufKey, 'thinking')
      await streamAgentTurn(
        conversationId,
        'resume',
        workspace,
        handleStreamEvent(bufKey, asstId),
        ac.signal,
        [],
        [],
        true,
        (mc) => setModelCall(bufKey, mc),
      )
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
      setSendingKey((k) => (k === bufKey ? null : k))
    }
  }

  const stop = () => {
    // Cancel server-side (mid-loop) and abort the client stream — both
    // scoped to the conversation on screen (issue #10: a background chat's
    // run must keep running).
    if (conversationId !== null) void cancelAgent(conversationId).catch(() => {})
    const key = useAgent.getState().bufferKey()
    useAgent.getState().abortByConv[key]?.abort()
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
      className="flex justify-center p-3"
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
      <div data-impeccable-variants="91034e4e" data-impeccable-variant-count="3" style={{ display: "contents" }}>
        {/* impeccable-variants-start 91034e4e */}
        {/* Original */}
        <div data-impeccable-variant="original">
          <div
            data-composer=""
            className={`imp-composer rounded-lg border bg-zinc-800/50 transition-colors ${
              dragOver
                ? 'border-blue-500 border-dashed'
                : ' border-zinc-800/50 focus-within:border-blue-500'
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
                      : 'Describe a task... (drop/paste/attach images or text files; type / to load a skill)'
              }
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
            <div className="imp-scope-rail">
              <AccessModeControl />
              <ChatScopePickers />
              <div className="ml-auto flex items-center gap-1">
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
                {micAvailable === true && (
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
        {/* Variants: insert below this line */}
<style data-impeccable-css="91034e4e">{`
@scope ([data-impeccable-variant="1"]) {
  :scope > .imp-composer--v1-hierarchy {
    border-radius: 12px;
  }
  :scope > .imp-composer--v1-hierarchy [contenteditable="true"] {
    font-size: 15px;
    line-height: 1.55;
  }
  :scope > .imp-composer--v1-hierarchy .imp-scope-rail {
    border-top: 1px solid rgb(64 64 64 / 50%);
    padding-top: 8px;
  }
  :scope > .imp-composer--v1-hierarchy .imp-composer-meta {
    opacity: 0.7;
  }
}
@scope ([data-impeccable-variant="2"]) {
  :scope > .imp-composer--v2-density [contenteditable="true"] {
    font-size: 13px;
    line-height: 1.4;
    padding: 4px 0;
  }
  :scope > .imp-composer--v2-density .imp-scope-rail button {
    padding: 3px;
  }
  :scope > .imp-composer--v2-density .imp-drop-note {
    font-size: 10px;
  }
  :scope > .imp-composer--v2-density .imp-composer-meta {
    padding: 4px 8px;
  }
}
@scope ([data-impeccable-variant="3"]) {
  :scope > .imp-composer--v3-accent {
    border-radius: 12px;
  }
  :scope > .imp-composer--v3-accent .imp-send--v3-accent {
    background: rgb(37 99 235 / var(--imp-accent-amount, 0.7));
    border-color: rgb(37 99 235 / var(--imp-accent-amount, 0.7));
    color: white;
    border-radius: 6px;
    padding: 5px 10px;
  }
  :scope > .imp-composer--v3-accent .imp-send--v3-accent:hover {
    background: rgb(37 99 235 / calc(var(--imp-accent-amount, 0.7) * 1.15));
  }
}
`}</style>
<div
            data-impeccable-variant="1"
            data-composer=""
            className={`imp-composer imp-composer--v1-hierarchy rounded-xl border bg-zinc-800/50 transition-colors ${
              dragOver
                ? 'border-blue-500 border-dashed'
                : ' border-zinc-800/50 focus-within:border-blue-500'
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
                      : 'Describe a task... (drop/paste/attach images or text files; type / to load a skill)'
              }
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
            <div className="imp-scope-rail">
              <AccessModeControl />
              <ChatScopePickers />
              <div className="ml-auto flex items-center gap-1">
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
                {micAvailable === true && (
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
<div
            data-impeccable-variant="2"
            style={{ display: "none" }}
            data-composer=""
            className={`imp-composer imp-composer--v2-density rounded-lg border bg-zinc-800/50 transition-colors ${
              dragOver
                ? 'border-blue-500 border-dashed'
                : ' border-zinc-800/50 focus-within:border-blue-500'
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
                      : 'Describe a task... (drop/paste/attach images or text files; type / to load a skill)'
              }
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
            <div className="imp-scope-rail">
              <AccessModeControl />
              <ChatScopePickers />
              <div className="ml-auto flex items-center gap-1">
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
                {micAvailable === true && (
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
<div
            data-impeccable-variant="3"
            style={{ display: "none" }}
            data-composer=""
            className={`imp-composer imp-composer--v3-accent rounded-xl border bg-zinc-800/50 transition-colors ${
              dragOver
                ? 'border-blue-500 border-dashed'
                : ' border-zinc-800/50 focus-within:border-blue-500'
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
                      : 'Describe a task... (drop/paste/attach images or text files; type / to load a skill)'
              }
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
            <div className="imp-scope-rail">
              <AccessModeControl />
              <ChatScopePickers />
              <div className="ml-auto flex items-center gap-1">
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
                {micAvailable === true && (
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
                    className="imp-send imp-send--v3-accent"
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
        {/* Variants: insert below this line */}
        {/* impeccable-variants-end 91034e4e */}
      </div>
      </div>
    </div>
  )
}
