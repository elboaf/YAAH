import { create } from 'zustand'
import { getConversation, getConfig, listAgents, summarizeObjectiveText, type ScheduledAgent, type StoredMessage } from './api'
import { normalizeAskOptions } from './askOptions'

let toastSeq = 0

export type Role = 'user' | 'assistant' | 'tool' | 'system'

/** #855: one sub-goal of the durable checklist (the ycode multi-goal card).
 *  Mirrors the backend's TodoWrite item shape. */
export interface TodoItem {
  content: string
  status: 'pending' | 'in_progress' | 'completed'
  priority: 'high' | 'medium' | 'low'
}

export interface ToolCall {
  id: string
  name: string
  args?: unknown
  result?: unknown
  /** Live output tail while the tool runs (tool_progress chunks). */
  output?: string
  /** Client clock ms when the call started / finished (liveness UI). */
  startedAt?: number
  finishedAt?: number
  /** Server-measured wall time of the call (#445). Present once the
   *  tool_result event lands and on reloaded history; absent for
   *  never-finished calls (rendered open-ended, not as 0.0s). */
  durationMs?: number
  /** Content length of the owning message when the call started (#63):
   *  lets the renderer place answered ask_user cards in chronological
   *  order, between the emissions before and after the question. */
  contentOffset?: number
  /** Live sub-agent run state (spawn_agent calls only). */
  subAgent?: SubAgentRun
}

/** Cap on the streamed-output tail kept per tool call, so a chatty build
 *  can't grow memory unbounded. */
export const TOOL_OUTPUT_CAP = 8_000

/** Cap on the telemetry tape per conversation (a tail is kept). */
export const TAPE_CAP = 16_000

/** A nested tool call inside one sub-agent run. */
export interface SubAgentToolCall {
  id: string
  name: string
  args?: unknown
  result?: unknown
  output?: string
  startedAt?: number
  finishedAt?: number
  /** Server-measured wall time (#445). */
  durationMs?: number
}

/** A live sub-agent run (spawn_agent tool call in flight). */
export interface SubAgentRun {
  agentId: number
  agentType: string
  prompt: string
  status: 'running' | 'completed' | 'error' | 'cancelled' | 'max_turns' | 'hung'
  /** Streamed assistant emissions from the sub-agent, newline-separated. */
  text: string
  /** Latest assistant emission, kept separately for the collapsed one-line preview. */
  preview?: string
  /** A tool boundary has passed and the next text chunk starts a new emission. */
  awaitingEmission?: boolean
  /** Tool calls inside the sub-agent's block. */
  tools: SubAgentToolCall[]
  /** Bounded, UI-only telemetry tail scoped to this spawn call. */
  telemetry: string
  turns?: number
  note?: string
  /** Total server-measured run time of the spawn (#445), from the
   *  spawn_agent tool row's duration_ms on reload. */
  durationMs?: number
}

export interface ChatMessage {
  id: string
  role: Role
  content: string
  /** Stored image rel paths (the backend's image store), rendered via imageUrl(). */
  images?: string[]
  /** Structured text attachments (#142): one {name,size,content?|path?}
   *  record per file; the bubble shows a filename+size chip, the model
   *  context is rebuilt server-side. */
  attachments?: Array<{ name: string; size: number; content?: string; path?: string }>
  /** Skills invoked for this turn via $name in the text (live display only). */
  skills?: string[]
  toolCalls?: ToolCall[]
  /** Sub-agent run snapshot (persisted spawn_agent result, history load). */
  subAgent?: SubAgentRun
  /** Spoken briefing from the stream's `say` event (#66): speech-only,
   *  never rendered. Captured live so the narrator can prefer it over the
   *  emission's verbatim sentences; not persisted on the backend. */
  say?: string
  /** Client-side echo of a message queued during this run (#7): rendered
   *  optimistically when queued; the backend's user_injected event (which
   *  persists the row) reconciles it into a real message at the boundary. */
  queued?: boolean
  /** The approved plan this message implements (set at the exit_plan
   *  approval boundary; rendered as a header above the execution). */
  implementsPlan?: string
  /** #198: structural tag from the persisted row — a scheduled fire's
   *  effective prompt carries {"agent_prompt": true} and renders as a
   *  collapsed chip instead of a full-text bubble. #1333: a peer-note
   *  row carries {"peer_note": {...}} and renders as a labeled chip. */
  meta?: { agent_prompt?: boolean;
           /** #1382: the drained fire's slot label ("07:00") - the chip's title. */
           fire_label?: string;
           peer_note?: { sender_conv_id?: number | null;
                         sender_name?: string };
           /** #1334: a watch-notice row carries {"watch_notice": {...}}
            *  and renders as a labeled chip (same family as peer notes). */
           watch_notice?: { target_conv_id?: number | null;
                           target_name?: string; end_state?: string };
           /** #1366: a handoff-brief receipt row carries
            *  {"handoff_brief": {...}} and renders as a labeled chip. */
           handoff_brief?: { conversation_id?: number | null;
                            goal?: string } } | null
  /** #1386: attribution flag of the persisted `say` line - true when the
   *  line is the heuristic fallback, not a model briefing. Round-tripped by
   *  the remote transcript edit (the local path re-reads it from history). */
  sayIsFallback?: boolean | null
  /** #1386 review: for a COALESCED assistant block, the character
   *  offsets in `content` where each pooled emission's text starts
   *  (buildMessages joins emissions with a newline; offsets[i] is where
   *  emission i begins). Kept for display/diagnostics; the remote
   *  transcript edit no longer splits block text at these offsets - it
   *  edits each emission as its own textarea (see `emissionRowIds` +
   *  `emissionTexts`), so an edit can never shift text between rows. */
  emissionOffsets?: number[]
  /** #1386 review: the SOURCE row ids pooled into a coalesced block, in
   *  join order. Absent = single-emission block (the block maps to its
   *  own `id` row). */
  emissionRowIds?: number[]
  /** #1386 review: per-emission edit drafts for a coalesced block - one
   *  textarea per pooled row; undefined until the user edits that
   *  emission. The remote transcript edit renders one textarea per entry
   *  and commits each row's edited text to ITS OWN row. */
  emissionTexts?: Array<string | undefined>
}

export type AgentStatus = 'idle' | 'thinking' | 'running-tool' | 'error'

// #564: a zustand selector must return a STABLE reference for the same
// state — `?? []` inside a selector manufactures a fresh array on every
// store check, so useSyncExternalStore "changes" every render and React
// tears the tree down (Maximum update depth exceeded → the uniform grey
// window). One shared frozen empty array keeps every selector stable.
export const EMPTY_MESSAGES: readonly ChatMessage[] = Object.freeze([])

/** Stable messages-for-conversation selector (see EMPTY_MESSAGES above). */
export function selectMessages(s: { conversationId: number | null; messagesByConv: Record<string, ChatMessage[]> }): readonly ChatMessage[] {
  const key = s.conversationId === null ? 'draft' : String(s.conversationId)
  return s.messagesByConv[key] ?? EMPTY_MESSAGES
}

/** #844 (follow-up): the current goal-verification iteration for a buffer —
 *  one more than the number of verifier verdict rows already present. A
 *  fresh buffer has none, so it is 1 (the initial attempt); each
 *  `beginGoalIteration` appends a `{goal:{…}}` system row and the count
 *  advances. Derived from the rendered rows, so it stays consistent with
 *  what the user sees and survives resume (replayed goal rows count). */
export function goalIterationCount(messages: readonly ChatMessage[]): number {
  let goalRows = 0
  for (const m of messages) {
    if (m.role !== 'system') continue
    try {
      const parsed = JSON.parse(m.content)
      if (parsed && typeof parsed === 'object' && 'goal' in (parsed as object)) goalRows++
    } catch {
      // not JSON — not a goal row
    }
  }
  return goalRows + 1
}


/** A live ask_user question waiting for the user's answer. */
export interface PendingQuestion {
  callId: string
  question: string
  options: Array<{ label: string; description?: string }>
  /** #1456 (ez-grill): set when this card is an ask_round - a whole
   *  grilling round on one card. `question`/`options` stay empty for a
   *  round; the rows live in `round`. The backend registration carries
   *  kind:"ask_round" (hydration) and the live tool_start frame carries
   *  the tool name; both land here. */
  round?: RoundQuestion[]
  /** Buffer the asking turn streams into; the card renders only when that
   *  conversation is on screen (a hidden turn's question must not leak). */
  convKey: string
  /** #1229 review round 6: the tape sequence of the ask frame that
   *  opened this card (hub-delivered or tape-restored). A recovery
   *  read landing later must never regress the card to an OLDER
   *  question than this one. */
  tapeSeq?: number
  /** #1229 review round 6: when this card was set (hub delivery or
   *  tape restore). A DELAYED tape read whose registration is null
   *  carries no sequence - the card's own recency is the guard: a
   *  card opened after the read started is newer by definition. */
  openedAt?: number
}

/** #1456 (ez-grill): one question of an ask_round, as the model emitted
 *  it. `recommended` is a label or an index-as-string; the card resolves
 *  it to a label (resolveRecommended) for the pre-fill. */
export interface RoundQuestion {
  question: string
  options: Array<{ label: string; description?: string }>
  recommended?: string
}

/** #1456: resolve a round question's `recommended` to an option label.
 *  A label matches directly; a numeric string matches by position; an
 *  unknown value degrades to undefined (the row shows no pre-fill) -
 *  never a throw (the model owns this payload, #564 discipline). */
export function resolveRecommended(q: RoundQuestion): string | undefined {
  const rec = q.recommended
  if (typeof rec !== 'string') return undefined
  const hit = q.options.find((o) => o.label === rec)
  if (hit) return hit.label
  // #1456 review: Number('') and Number(' ') are both 0, so a blank
  // recommendation would silently pre-select option 0. Blank stays
  // unanswered; a valid numeric index still resolves by position.
  if (rec.trim() === '') return undefined
  const idx = Number(rec)
  if (Number.isInteger(idx) && idx >= 0 && idx < q.options.length) {
    return q.options[idx].label
  }
  return undefined
}

/** #1456: normalize a model-owned `questions` payload (ask_round args).
 *  Mirrors normalizeAskOptions' discipline: a non-array is [], entries
 *  without a string question are dropped, options go through
 *  normalizeAskOptions, `recommended` survives only as a string. */
export function normalizeRoundQuestions(raw: unknown): RoundQuestion[] {
  if (!Array.isArray(raw)) return []
  const out: RoundQuestion[] = []
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') continue
    const e = entry as Record<string, unknown>
    if (typeof e.question !== 'string' || !e.question.trim()) continue
    out.push({
      question: e.question,
      options: normalizeAskOptions(e.options),
      ...(typeof e.recommended === 'string' ? { recommended: e.recommended } : {}),
    })
  }
  return out
}

/** #1456: the tool result's answer rows (the backend's ask_round result:
 *  {answers: [{question, answer, changed}]} or a not-answered note). */
export interface RoundAnswerRow {
  question: string
  answer: string
  changed?: boolean
}

/** Access modes for the global tool-approval gate (PLAN-access-modes.md). */
export type AccessMode = 'ask' | 'plan' | 'full'

/** Transient toast (issue #41: scheduled-run failure/success notices). */
export interface Toast {
  id: number
  kind: 'error' | 'success' | 'info'
  title: string
  body?: string
}

/** A tool call waiting for the user's approve/deny under ask mode. */
export interface PendingApproval {
  callId: string
  tool: string
  args: Record<string, unknown>
  /** Buffer of the turn that asked; only rendered when on screen. */
  convKey: string
  /** #1229 review round 16: install recency (Date.now()). A tape read
   *  that began before a live frame landed must not replace or clear
   *  the newer live card - the question lane's guard, mirrored. */
  openedAt?: number
  /** #1245 re-review: the tape sequence of the gate's frame - a
   *  replayed older set must not overwrite a newer installed card. */
  tapeSeq?: number
  /** #1245 re-review (epoch scoping): the backend epoch the gate's tape
   *  sequence came from - the sequence comparison only applies WITHIN
   *  one epoch (a new backend restarts the sequences at 0). */
  tapeEpoch?: string
}

/** The agent's exit_plan call waiting for approval under plan mode. The run
 *  is blocked on it; approving ends plan mode and resumes the SAME turn. */
export interface PendingPlanApproval {
  callId: string
  plan: string
  /** Buffer of the turn that asked; only rendered when on screen. */
  convKey: string
  /** #1229 review round 16: install recency (Date.now()). Same
   *  stale-read guard as PendingApproval.openedAt. */
  openedAt?: number
  /** #1245 re-review: the tape sequence of the gate's frame (mirrors
   *  PendingApproval.tapeSeq). */
  tapeSeq?: number
  /** #1245 re-review (epoch scoping): the backend epoch the tape
   *  sequence came from (mirrors PendingApproval.tapeEpoch). */
  tapeEpoch?: string
}

interface AgentState {
  conversationId: number | null
  /**
   * Per-conversation message buffers, keyed by conversation id with 'draft'
   * for the unsaved new chat. A stream in flight writes into the buffer it
   * captured at send time, so switching conversations mid-turn is safe:
   * the hidden turn keeps streaming into its own buffer (Q11: free switching).
   */
  messagesByConv: Record<string, ChatMessage[]>
  /** Key of the buffer on screen: conversationId ?? 'draft'. */
  bufferKey: () => string
  /**
   * Per-conversation run status. Multiple chats can run at once (issue #10);
   * everything that means "the run I'm looking at" derives from the on-screen
   * conversation's entry via useStatus(). A stream writes its own
   * conversation's entry, so a hidden turn never clobbers the visible one.
   */
  statusByConv: Record<string, AgentStatus>
  setStatus: (key: string, s: AgentStatus) => void
  /**
   * Live model-call state per conversation (issue #43): set when the backend
   * emits `model_call` (a chat call dispatched, no response yet), cleared on
   * the first stream activity of any kind (thinking deltas count — reasoning
   * tokens mean the model is already responding). The status strip renders
   * "waiting for <provider> · <elapsed>s" from it so a silent turn is
   * answerable — network vs provider vs quietly working — at a glance.
   */
  modelCallByConv: Record<string, { provider: string; model: string; startedAt: number } | null>
  setModelCall: (key: string, mc: { provider: string; model: string; startedAt: number } | null) => void
  /**
   * Sidebar finish signal, keyed by convKey (issue #25): 'ok' | 'error'. Set
   * by setStatus when a turn ends (running -> idle/error) while its chat is
   * in the background; ConversationRow renders a green bar / red pill until
   * the chat is opened. Not persisted - a finish signal from a previous
   * session is stale the moment the app restarts.
   */
  finishedByConv: Record<string, 'ok' | 'error'>
  /**
   * The on-screen remote chat's key (`remote:<host>:<conv>`), or null — the
   * remote-path mirror of `conversationId` (issue #308). The remote viewer is
   * a dialog, not a numbered conversation, so `conversationId` cannot track
   * it; the #25 "don't signal the chat you're watching" rule reads both.
   */
  activeRemoteKey: string | null
  setActiveRemoteKey: (key: string | null) => void
  clearFinished: (key: string) => void
  /** Per-conversation stream/failed-send error (rendered by the owning chat). */
  errorByConv: Record<string, string | null>
  setError: (key: string, e: string | null) => void
  /** Client-side echo of messages queued during a run (#7): tempId links
   *  the optimistic transcript row to the backend's queued item id, so the
   *  user_injected event can promote the right echo into a real message. */
  queueEchoByConv: Record<string, Array<{ id: number; tempId: string; text: string; images?: string[]; skills?: string[] }>>
  setQueueEcho: (key: string, items: Array<{ id: number; tempId: string; text: string; images?: string[]; skills?: string[] }>) => void
  /** True while a steer interrupt is in flight (#7) - the pill's button
   *  shows "steering..." until the injection lands. */
  steerByConv: Record<string, boolean>
  setSteer: (key: string, on: boolean) => void
  workspace: string
  /**
   * #51/#76, #685: the current global defaults, hydrated from /api/config
   * by refreshGlobals. The composer rail's picks write them (a pick in a
   * fresh draft or normal chat moves the default in lockstep; agent chats
   * are exempt) — they are defaults for NEW chats and empty scopes only;
   * saved chats never follow them.
   */
  globalModel: string
  globalEffort: string
  /** Refresh the global defaults from the backend (picker/save points). */
  refreshGlobals: () => Promise<void>
  /**
   * Draft destination (issues #32/#88/#94): which workspace the draft chat
   * files under AND runs its first turn in. newConversation pins the draft
   * to the workspace active at creation (every entry point selects its
   * category first), and pttRelease re-pins at the release — the commit
   * point — so the seconds-long transcription window can neither re-file
   * the chat nor retarget the send. The destination card's Change… picker
   * overrides; the pin survives active-workspace churn until the first
   * send. Cleared on adopt (the chat is filed) and after a failed PTT send
   * (nothing was filed — the next typed draft must not inherit it). null =
   * follow the live workspace (pre-draft resets only).
   */
  draftDestination: string | null
  pinDraftDestination: (ws: string | null) => void
  /**
   * #51/#76: the draft chat's pinned model + effort, held client-side until
   * the first send (a draft has no row yet). Same lifecycle as
   * draftDestination: pinned from the sidebar/Settings defaults at
   * draft creation, editable by the header pickers, written into the
   * conversation row at createConversation, cleared on adopt.
   */
  draftScope: { model: string; effort: string; subagent_model: string } | null
  setDraftScope: (scope: { model?: string; effort?: string; subagent_model?: string }) => void
  /** File currently open in the preview side panel (Q44). */
  previewPath: string | null
  setPreviewPath: (p: string | null) => void

  /** Image currently open in the full-res viewer (#50): a `data:` URL
   *  (optimistic attachment) or a stored rel path under
   *  the backend's image store (attachment thumbnails, trace tool results).
   *  Global so any entry point — chat bubbles, trace cards, sub-agent
   *  output — opens the same top-layer lightbox. */
  lightboxSrc: string | null
  setLightboxSrc: (s: string | null) => void

  /** Question the agent is currently waiting on, per conversation (keyed by
   *  convKey). Multiple chats can each have one waiting. */
  /** #1229 review round 16: when THIS client last changed the
   *  conversation's question lane (a set, an answer, or a clear -
   *  every write through setPendingQuestion/syncTapeQuestion). A
   *  tape read that started BEFORE this stamp is stale: it must not
   *  replace or clear a newer live card. */
  questionLaneAt: Record<string, number>
  pendingQuestions: Record<string, PendingQuestion>
  setPendingQuestion: (q: PendingQuestion | null | ((prev: PendingQuestion | null) => PendingQuestion | null)) => void
  /** #93: apply one tapeQuestionAction from the scheduled-run tape poll.
   *  Null is a no-op so the poll can feed every event through unchecked. */
  syncTapeQuestion: (action: TapeQuestionAction | null) => void
  /** #1229 review round 16: the approval/plan recovery lane - installs
   *  or clears the gate cards from tape frames, mirroring
   *  syncTapeQuestion. */
  syncTapeGate: (action: TapeGateAction | null) => void

  /** Tool call awaiting approve/deny under the access-mode gate, per conv. */
  pendingApprovals: Record<string, PendingApproval>
  setPendingApproval: (a: PendingApproval | null | ((prev: PendingApproval | null) => PendingApproval | null)) => void

  /** exit_plan call awaiting approve/revise under plan mode, per conv. */
  pendingPlanApprovals: Record<string, PendingPlanApproval>
  setPendingPlanApproval: (p: PendingPlanApproval | null | ((prev: PendingPlanApproval | null) => PendingPlanApproval | null)) => void

  /** Live copy of the configured access mode (loaded at startup, updated by
   *  the header control and by plan-mode's approve-plan flow). */
  accessMode: AccessMode
  setAccessMode: (m: AccessMode) => void

  /** #207: render captured <say> briefings on their messages in the chat
   *  tape (Voice-tab toggle; hydrated at startup + on providers-changed,
   *  mirroring the access-mode pattern). */
  sayInChat: boolean
  setSayInChat: (on: boolean) => void

  /**
   * Per-conversation context-size and cost readout: exact usage.prompt_tokens
   * of the latest model call, cumulative billed cost and completion tokens
   * for the session (#627). Written from the stream's usage event.
   */
  contextByConv: Record<string, { tokens: number; window: number | null; model: string | null; cost: number | null; completionTokens: number | null; spend?: { spent: number | null; ceiling: number | null; estimated: boolean } | null }>
  setContext: (convId: number, tokens: number, window: number | null, model: string | null, cost?: number | null, completionTokens?: number | null, spend?: { spent: number | null; ceiling: number | null; estimated: boolean } | null) => void

  /**
   * Live model-generated chat titles (issue #60), keyed by convKey. The
   * backend emits a `title` event after the first turn of a fresh chat;
   * ConversationRow reads this slice before the row's own (stale) title,
   * so the sidebar follows without waiting for a list refetch.
   */
  titleByConv: Record<string, string>
  setTitle: (convId: number, title: string) => void
  /** #1466 review: conversations whose title the user set manually. The
   *  live-title event handlers skip these ids so a queued automatic title
   *  event cannot clobber the optimistic rename in the sidebar. */
  manualTitleByConv: Record<string, string>
  setManualTitle: (convId: number, title: string) => void
  /** #844 (follow-up): the durable session objective per conversation, keyed
   *  by conversation id. Set from the conversation row's `session_goal` when
   *  the chat loads, or from the first user message on a fresh turn (before
   *  metadata arrives). Drives the top-of-chat objective card. */
  objectiveByConv: Record<string, string>
  setObjective: (key: string, objective: string, opts?: { model?: string }) => void
  /** #893 (part 2): the model-produced goal SUMMARY per conversation, keyed
   *  by conversation id. Display-only — the verbatim objectiveByConv is the
   *  source of truth; this field holds only the rendered line (the overlay
   *  falls back to summarizeObjective's 90-char cap when it is absent or
   *  the call is still in flight). Ephemeral: nothing persists it. */
  objectiveSummaryByConv: Record<string, string>
  /** #893 (part 2): what each stored summary line was produced FROM, keyed
   *  by conversation id. The dedupe guard: a re-seed of the SAME objective
   *  finds a matching entry and skips the model call; a completion is
   *  accepted only while the objective still matches (out-of-order
   *  responses for an older objective are discarded). */
  objectiveSummaryOfByConv: Record<string, { objective: string; model: string }>
  /** #895: buffers with a run live RIGHT NOW (send() set it at run-start,
   *  clears it in its finally). The row-seed (ChatScopePickers) skips the
   *  objective for a live run — at run-start the row still holds the PREVIOUS
   *  run's session_goal, so a mid-run read would clobber the fresh one. */
  runLiveByConv: Record<string, boolean>
  setRunLive: (key: string, live: boolean) => void
  /** #1182: assistant message ids the live mirror (RunHubMirror) opened for
   *  a run it does NOT own. ChatPanel's narration effects skip these rows:
   *  the initiating client owns the voice, a mirrored run stays silent.
   *  Entries are removed on the run's terminal frame and when loadHistory
   *  replaces the buffer (the mirrored ids no longer exist).
   *  #1182 review round 11: this list is DERIVED state - the owner map
   *  (mirroredOwnerByConv) is the authoritative registry, and every write
   *  keeps the two in sync from the same retained-id set. */
  mirroredAssistantIds: string[]
  /** #1182 review: the conversation each mirrored placeholder id belongs
   *  to - the prune in loadHistory can then scope itself to the
   *  conversation being loaded instead of dropping every id the rebuilt
   *  rows do not contain (a foreign conversation's delayed history
   *  response would otherwise strip a live run's silence marker). */
  mirroredOwnerByConv: Record<string, string>
  setMirroredAssistantIds: (ids: string[]) => void
  /** #855: the durable multi-goal checklist per conversation, keyed by
   *  conversation id. Seeded from the conversation row's `session_todos`
   *  (authoritative — survives resume/restart) and updated live by
   *  TodoWrite tool_result events. Drives the goal card's checklist. */
  todosByConv: Record<string, TodoItem[]>
  setTodos: (key: string, todos: TodoItem[]) => void
  /** #856 follow-up: per-conversation checklist revision. Incremented on a
   * live TodoWrite result so a late transcript response can be rejected if it
   * would clobber a newer live update. */
  checklistRevisionByConv: Record<string, number>
  bumpChecklistRevision: (key: string) => void

  /**
   * Per-conversation telemetry tape: one ever-growing line that every tool
   * event of the session appends into (call, arguments, streamed output,
   * response, timing). Survives individual tool calls, thinking gaps, and
   * turn boundaries; capped to a tail so it can't grow unbounded.
   */
  tapeByConv: Record<string, string>
  appendTape: (key: string, chunk: string) => void
  resetTape: (key: string) => void
  // Both the socket and scheduled poll deliver into the same tape.
  tapeDeliveredSeqs: Record<string, { epoch?: string; cursor: number; ahead: Set<number> }>
  claimTapeSeq: (key: string, seq: number) => boolean
  tapeContiguousSeq: (key: string) => number
  noteTapeEpoch: (key: string, epoch?: string) => boolean
  advanceTapeFloor: (key: string, floor: number) => void

  // ---- scheduled agents (issue #41) ----
  /** All agents, refreshed from /api/agents by the watcher + CRUD callers. */
  agents: ScheduledAgent[]
  /** conversation id (string key) -> agent id, for agent-chat composer gating. */
  agentChatByConv: Record<string, string>
  /** Reports success/failure to the caller (#1460 review): the delete
   *  dialog must not treat a failed lookup as 'no pinned agent'. */
  refreshAgents: () => Promise<boolean>
  /** True while the last /api/agents load failed - the delete dialog
   *  refuses an agent-chat delete until the lookup succeeds (#1460). */
  agentsLoadFailed: boolean
  /** Per-agent last_finished_at already toasted, so the poller fires once. */
  agentsToastedThrough: Record<string, string>
  setAgentsToastedThrough: (agentId: string, iso: string) => void

  toasts: Toast[]
  pushToast: (t: Omit<Toast, 'id'>) => void
  dismissToast: (id: number) => void

  setWorkspace: (ws: string) => void
  newConversation: () => void
  setConversationId: (id: number) => void
  /** First send of a new chat: re-key the live 'draft' buffer to the real
   * conversation id in one atomic update. Background PTT adoption preserves
   * whichever conversation the user selected while transcription ran. */
  adoptDraft: (id: number, opts?: { preserveSelection?: boolean }) => void
  /** After a failed PTT send on an unfiled draft: drop the release-time
   *  destination pin (#88) so the next typed draft follows the live
   *  workspace again. */
  clearOrphanedDraftPin: () => void
  /** Abort controller per in-flight run, keyed by buffer key (issue #10:
   *  several conversations can stream at once). */
  abortByConv: Record<string, AbortController>
  setAbortController: (key: string, c: AbortController | null) => void
  appendUserMessage: (
    key: string,
    text: string,
    images?: string[],
    skills?: string[],
    queued?: boolean,
    attachments?: Array<{ name: string; size: number; content?: string; path?: string }>,
  ) => string
  appendAssistantPlaceholder: (key: string) => string
  /** Open an assistant placeholder AND register it as mirror-owned in
   *  one step (#1182: the say branch opens placeholders outside the
   *  generic first-live-event registration). */
  appendMirroredAssistantPlaceholder: (key: string) => string
  /** Start a fresh assistant emission after injected user rows, optionally with its first text delta. */
  startAssistantEmissionAfterUser: (key: string, firstText?: string) => string | null
  /** #1333 review round 6 (CodeRabbit): the mirror-side twin of the above -
   *  opens the fresh emission AND registers its narration-silence marker in
   *  one step (a mirrored row must never narrate; a plain emission does not
   *  register, so the say-only mirror cannot narrate either). Returns null
   *  when the buffer does not end with a user row - the caller keeps the
   *  previous emission id (no empty row is appended). */
  appendMirroredAssistantEmissionAfterUser: (key: string, firstText?: string) => string | null
  /** #844: a post-turn verifier rejected a natural completion. Append the
   *  verifier verdict as a system row, then open a fresh empty assistant
   *  emission for the steered re-run, so the goal row sits BETWEEN the two
   *  iterations (not after both are concatenated). Returns the new emission
   *  id so the caller can route the next text deltas onto it. */
  beginGoalIteration: (key: string, goal: { phase?: string; passed?: boolean; reason?: string; nextAction?: string }) => string | null
  /** Capture a `say` briefing onto its message (#66): speech-only, never
   *  rendered; consumed by the narrator when the emission completes. */
  setSay: (key: string, msgId: string, say: string) => void
  /** Reconcile one injected queued message (#7): the optimistic `queued`
   *  echo becomes a real user message at the injection point. */
  reconcileInjected: (key: string, tempId: string, images?: string[], skills?: string[]) => void
  markQueuedAsNormal: (key: string, tempId: string) => void
  /** Remove a queued echo that never landed (hard Stop held the queue,
   *  user removed it from the pill). */
  dropQueuedEcho: (key: string, tempId: string) => void
  /** UI-generated rows outside the streaming protocol (git command trace
   *  rows). Persisted by the backend; live list only. */
  appendRawMessage: (key: string, msg: ChatMessage) => void
  trimMirroredPrefix: (key: string, msgId: string, length: number) => void
  appendTextDelta: (key: string, msgId: string, text: string, beforeSuffix?: number) => void
  /** Remove one optimistic message (failed-send rollback). */
  removeMessage: (key: string, msgId: string) => void
  startToolCall: (key: string, msgId: string, callId: string, name: string, args: unknown) => void
  finishToolCall: (
    key: string,
    msgId: string,
    callId: string,
    result: unknown,
    durationMs?: number,
  ) => void
  appendToolOutput: (key: string, msgId: string, callId: string, chunk: string) => void
  /** At an approved exit_plan tool_result: close the planning message and
   *  open a fresh assistant message (flagged with the plan) for everything
   *  the rest of the turn emits. Returns the new message id, or null when
   *  the call was not on msgId or was not approved (plan continues). */
  splitAtPlanApproval: (key: string, msgId: string) => string | null

  /** Sub-agent live state (spawn_agent calls). */
  startSubAgent: (key: string, msgId: string, callId: string, agentId: number, agentType: string, prompt: string) => void
  subAgentTextDelta: (key: string, msgId: string, callId: string, text: string) => void
  subAgentToolStart: (key: string, msgId: string, callId: string, toolCallId: string, name: string, args: unknown) => void
  subAgentToolProgress: (key: string, msgId: string, callId: string, toolCallId: string, chunk: string) => void
  subAgentToolResult: (
    key: string,
    msgId: string,
    callId: string,
    toolCallId: string,
    result: unknown,
    durationMs?: number,
  ) => void
  appendSubAgentTelemetry: (key: string, msgId: string, callId: string, chunk: string) => void
  finishSubAgent: (
    key: string,
    msgId: string,
    callId: string,
    status: string,
    turns: number,
    note?: string,
    durationMs?: number,
  ) => void
  /** Mark every still-running sub-agent on a message as interrupted and
   *  settle its unfinished tool chips — called when the stream ends
   *  (done, stopped, error, or abort) so no block pulses forever. */
  settleSubAgents: (key: string, msgId: string) => void

  /** Load a conversation's persisted history into its local-owner buffer. */
  /** #1455: transcript windowing state. ``hasMoreByConv`` marks a buffer
   *  whose rows are a TAIL window (older rows exist server-side); the
   *  scroll-up effect clears it when a page returns empty. */
  hasMoreByConv: Record<string, boolean>
  /** #1455: PREPEND an older page (the scroll-up cursor result) to the
   *  conversation's window. The page is already ASC; the raw rows merge
   *  by row id FIRST and the display messages rebuild from the combined
   *  rows - coalesced emissions are not duplicated and a tool result
   *  finds its assistant caller even across a page boundary. The fold
   *  marker (if the buffer carries one) stays at the head: the page's
   *  rows are older than every row the buffer holds. */
  prependHistory: (convId: number, rows: StoredMessage[], hasMore: boolean) => void
  /** #1455: the RAW persisted rows the conversation's buffer was built
   *  from, keyed like `messagesByConv`. The display buffer coalesces
   *  emissions and absorbs tool results, so its ids do not identify every
   *  source row; polls and pages merge raw rows by row id and rebuild the
   *  display messages from the combined rows. Absent entry = the buffer's
   *  persisted rows are unknown (a live-only buffer): a windowed merge
   *  cannot reconstruct them and keeps the fetched rows alone. */
  persistedRowsByConv: Record<string, StoredMessage[]>
  /** Load a conversation's persisted history into its local-owner buffer. */
  /** #1182 review round 11: `preserveIds` carries mirrored placeholder
   *  ids that must SURVIVE the rebuild - a live mirrored run's rows are
   *  not persisted yet, and a wholesale replace would drop them and
   *  orphan every later delta (curId would point at a removed row). */
  loadHistory: (
    convId: number,
    rows: StoredMessage[],
    opts?: {
      preserveIds?: string[]
      releaseProtected?: boolean
      /** #1217: the conversation's durable fold metadata (compaction_watermark
       *  / compaction_summary), when the caller has the row. loadHistory
       *  reconstructs the fold marker row from it so the marker survives a
       *  conversation reload. Absent = no reconstruction (never guessed). */
      compaction?: { watermark?: number | null; summary?: string | null } | null
      /** #1455: the rows are a bounded TAIL window - mark the buffer so the
       *  scroll-up effect can fetch older pages. Absent/false = the load
       *  carried the full transcript (or is a merge whose window state the
       *  caller does not know); the flag is then left untouched. */
      windowed?: boolean
    },
  ) => void
}

let nextId = 1
const genId = () => `m${nextId++}`

/**
 * Update one of the per-conversation pending-gate maps (ask_user question /
 * access-mode approval / plan approval). Callers use the same shapes as
 * before the multi-run change: an object (keyed by its convKey), null
 * (clear all), or a reducer applied to each existing entry — a null return
 * removes the entry, so the old `q && q.callId === x ? null : q` filters
 * keep working unchanged.
 */
/** A phantom ask_user card (#550): the model emitted an ask with no text
 *  and no options (args {} / empty question). The live card renders a blank
 *  "?" row that never resolves and parks the turn on nothing. Drop it at the
 *  single choke point every ingestion path uses to set a pending question,
 *  so the card never opens on an empty ask. A question with no text but real
 *  options is kept: the options are the card.
 *
 *  Scoped to ask_user questions: `PendingPlanApproval` (plan field) and
 *  `PendingApproval` (tool/args field) share this choke point and have no
 *  question/options, so the guard keys on the `question` field's presence. */
function isPhantomQuestion(q: {
  question?: unknown
  options?: unknown
  round?: unknown
}): boolean {
  // #1456: a round card's rows are the card - the empty question/options
  // fields are not a phantom.
  if (Array.isArray(q.round) && q.round.length > 0) return false
  return (
    'question' in q &&
    !String(q.question ?? '').trim() &&
    !(Array.isArray(q.options) && q.options.length > 0)
  )
}

function applyPending<T extends { convKey: string }>(
  map: Record<string, T>,
  q: T | null | ((prev: T | null) => T | null),
): Record<string, T> {
  if (typeof q === 'function') {
    const next = { ...map }
    for (const k of Object.keys(next)) {
      const r = q(next[k])
      if (r === null || r === undefined) delete next[k]
      else next[k] = r
    }
    return next
  }
  if (q === null) return {}
  if (isPhantomQuestion(q as { question?: unknown; options?: unknown })) {
    const next = { ...map }
    delete next[q.convKey]
    return next
  }
  return { ...map, [q.convKey]: q }
}

// ---- Scheduled-agent question cards (#93) -----------------------------------
// A scheduled run streams inside the backend; the open chat sees it only as
// tape events (AgentChatLiveFollow's poll). The ask_user tool_start carries
// the question payload (scheduler keeps args + call_id on the tape), the
// tool_result / turn-terminal events close it.

/** The store write a tape event translates to (null = ignore the event). */
export type TapeQuestionAction =
  | { op: 'set'; callId: string; question: string; options: Array<{ label: string; description?: string }>; round?: RoundQuestion[]; convKey: string }
  | { op: 'clear'; convKey: string }

/** #1229 review round 16: the tape event a missed approval or plan gate
 *  translates to (null = ignore). The recovery lane mirrors
 *  tapeQuestionAction: 'set' installs the card (by call_id), 'clear'
 *  retires the conversation's card (the decision frame, a tool_result,
 *  or a terminal event). */
export type TapeGateAction =
  | { op: 'set-approval'; callId: string; tool: string; args: Record<string, unknown>; convKey: string; tapeSeq?: number; epoch?: string }
  | { op: 'set-plan'; callId: string; plan: string; convKey: string; tapeSeq?: number; epoch?: string }
  | { op: 'clear'; convKey: string }

// ---------------------------------------------------------------------------
// #1375: the blocked row - one derived state word per sidebar chat row.
// Pure helpers only: the derivation reads state the client already holds
// (the pending-card maps, the status/finished lanes, the error lane) and
// never writes, never fetches, never calls a model.
// ---------------------------------------------------------------------------

/** Trim a reason line to the issue's ~80-char cap: cut at the last word
 *  boundary that fits, ellipsis when cut. Whitespace collapses first. */
export function trimReason(text: string, cap = 80): string {
  const t = text.replace(/\s+/g, ' ').trim()
  if (t.length <= cap) return t
  const cut = t.slice(0, cap + 1)
  const lastSpace = cut.lastIndexOf(' ')
  const body = (lastSpace > cap * 0.5 ? cut.slice(0, lastSpace) : cut.slice(0, cap)).trimEnd()
  return body + '\u2026'
}

/** The first line of a multi-line error, trimmed. The reason line quotes
 *  trimmed EXISTING text - never generated, never paraphrased. */
export function firstLine(text: string): string {
  const line = text.split(/\r?\n/).find((l) => l.trim().length > 0) ?? ''
  return trimReason(line)
}

/** The one derived state word for a sidebar chat row (#1375). Precedence
 *  mirrors the #25 status slot: waiting (any user-blocking gate) > errored
 *  (the newest run ended in error, nothing newer started) > running.
 *  'done' is intentionally quiet: finished rows carry no word. 'never'
 *  covers a chat that never had a run: no word, no noise. */
export type RowStateWord =
  | { kind: 'waiting'; reason: string; callId: string | null; answerable: boolean }
  | { kind: 'errored'; reason: string }
  | { kind: 'running'; reason: string }
  | { kind: 'done' }
  | { kind: 'never' }

export function rowStateWord(input: {
  question?: { question: string; callId: string } | null
  approvalTool?: string | null
  planPending?: boolean
  activityLabel?: string | null
  running: boolean
  finishedError: boolean
  errorText: string | null
  hasRun: boolean
}): RowStateWord {
  // Waiting: the newest pending card is an ask_user or an approval gate.
  // The reason is trimmed existing text - the question text, or the
  // approval's action name. An ask_round (empty question) is still
  // waiting, but its reason lives in the card rows, not the line.
  if (input.question) {
    return {
      kind: 'waiting',
      reason: trimReason(input.question.question),
      callId: input.question.callId,
      // Inline answer only for a plain ask_user with question text; an
      // ask_round and any approval gate open the chat instead.
      answerable: input.question.question.trim().length > 0,
    }
  }
  if (input.approvalTool) {
    return { kind: 'waiting', reason: trimReason(input.approvalTool), callId: null, answerable: false }
  }
  if (input.planPending) {
    return { kind: 'waiting', reason: 'plan approval', callId: null, answerable: false }
  }
  // Errored: the newest run ended in error and no newer run started.
  if (input.finishedError) {
    return { kind: 'errored', reason: input.errorText ? firstLine(input.errorText) : '' }
  }
  if (input.running) {
    return { kind: 'running', reason: input.activityLabel ? trimReason(input.activityLabel) : '' }
  }
  if (!input.hasRun) return { kind: 'never' }
  return { kind: 'done' }
}

export function tapeQuestionAction(
  ev: {
    type?: string
    name?: string
    call_id?: string
    args?: unknown
    text?: string
    result?: unknown
    chunk?: string
    message?: string
  },
  convKey: string,
): TapeQuestionAction | null {
  // Turn-terminal events close any card for this conversation, even one
  // whose tool_result was lost to a crash mid-question.
  if (ev.type === 'done' || ev.type === 'stopped' || ev.type === 'error') {
    return { op: 'clear', convKey }
  }
  // #1456: ask_round rides the same lane - its tool_start installs the
  // round card, its tool_result clears it.
  if (ev.name !== 'ask_user' && ev.name !== 'ask_round') return null
  if (ev.type === 'tool_start') {
    if (ev.name === 'ask_round') {
      const a = (ev.args ?? {}) as { questions?: unknown }
      return {
        op: 'set',
        callId: ev.call_id ?? '',
        question: '',
        options: [],
        // #564 discipline: the model owns this payload - normalize hard.
        round: normalizeRoundQuestions(a.questions),
        convKey,
      }
    }
    const a = (ev.args ?? {}) as {
      question?: string
      options?: Array<{ label: string; description?: string }>
    }
    return {
      op: 'set',
      callId: ev.call_id ?? '',
      question: a.question ?? '',
      // #564: the model owns this payload — a non-array here used to reach
      // AskUserCard's .map and unmount the whole tree. Normalize hard.
      options: normalizeAskOptions(a.options),
      convKey,
    }
  }
  if (ev.type === 'tool_result') return { op: 'clear', convKey }
  return null
}

/** #1229 review round 16: the tape event a missed APPROVAL or PLAN
 *  gate translates to (null = ignore). The recovery lane mirrors
 *  tapeQuestionAction: a terminal event clears the card, an
 *  approval_request/exit_plan tool_start installs it by call_id, and
 *  the decision frame (or the exit_plan tool_result) retires it.
 *  Kept SEPARATE from tapeQuestionAction so a gate action can never
 *  fall into the question reducer's clear branch. */
export function gateActionForEvent(
  ev: {
    type?: string
    name?: string
    call_id?: string
    args?: unknown
    tape_seq?: number
    epoch?: string
  },
  convKey: string,
): TapeGateAction | null {
  // #1245 re-review (CodeRabbit, unverified finding): the frame's tape
  // sequence rides through so syncTapeGate can reject a REPLAYED older
  // gate install over a newer live card (the call-id guard alone lets
  // an older frame with a different callId overwrite the newer one).
  // #1245 re-review (epoch scoping): the backend epoch rides too - the
  // sequences restart in a new backend process, so the comparison is
  // only valid within one epoch. No producer currently carries it: the
  // hub frame's epoch lives on the ENVELOPE (RunHubFrame.epoch, stripped
  // before the event reaches here), and the tape snapshot's epoch is
  // snapshot-level (backend scheduler.py tape_snapshot), not per event -
  // the field is accepted so a future producer can stamp it.
  const tapeSeq = typeof ev.tape_seq === 'number' ? ev.tape_seq : undefined
  const epoch = typeof ev.epoch === 'string' && ev.epoch ? ev.epoch : undefined
  if (ev.type === 'done' || ev.type === 'stopped' || ev.type === 'error') {
    return { op: 'clear', convKey }
  }
  if (ev.type === 'tool_start' && ev.name === 'exit_plan') {
    const a = (ev.args ?? {}) as { plan?: string }
    return { op: 'set-plan', callId: ev.call_id ?? '', plan: a.plan ?? '', convKey, ...(tapeSeq !== undefined ? { tapeSeq } : {}), ...(epoch !== undefined ? { epoch } : {}) }
  }
  if (ev.type === 'approval_request') {
    return {
      op: 'set-approval',
      callId: ev.call_id ?? '',
      tool: ev.name ?? 'tool',
      args: (ev.args ?? {}) as Record<string, unknown>,
      convKey,
      ...(tapeSeq !== undefined ? { tapeSeq } : {}),
      ...(epoch !== undefined ? { epoch } : {}),
    }
  }
  if (ev.type === 'approval_decision' || (ev.type === 'tool_result' && ev.name === 'exit_plan')) {
    return { op: 'clear', convKey }
  }
  return null
}

// The workspace is remembered across restarts: seeded synchronously from
// localStorage so the field is correct on first paint, then mirrored to the
// backend's config.json (the durable copy) whenever it changes.
// '' is the Default pseudo-workspace (no root directory).
const WORKSPACE_KEY = 'agent.workspace'
const DEFAULT_WORKSPACE = ''

function loadStoredWorkspace(): string {
  if (typeof localStorage === 'undefined') return DEFAULT_WORKSPACE
  try {
    const ws = localStorage.getItem(WORKSPACE_KEY)
    // Legacy value '.' meant "no workspace" too. A remote-namespaced value
    // is only meaningful while connected to that host; a fresh launch
    // starts local.
    if (!ws || ws === '.' || ws.startsWith('remote:')) return DEFAULT_WORKSPACE
    return ws
  } catch {
    return DEFAULT_WORKSPACE
  }
}

/** Persist the workspace: localStorage immediately, backend config.json async. */
export function persistWorkspace(ws: string): void {
  if (ws.startsWith('remote:')) {
    // Remote destinations are meaningful for the running client but the
    // local backend's last-workspace restore is intentionally local-only.
    return
  }
  if (typeof localStorage !== 'undefined') {
    try {
      localStorage.setItem(WORKSPACE_KEY, ws)
    } catch {
      /* storage unavailable (private mode etc.): backend copy still saves */
    }
  }
  void import('./api').then(({ updateLastWorkspace }) =>
    updateLastWorkspace(ws).catch(() => {}),
  )
}

/** Forget the stored workspace (the user switched to Default). */
function clearStoredWorkspace(): void {
  if (typeof localStorage !== 'undefined') {
    try {
      localStorage.removeItem(WORKSPACE_KEY)
    } catch {
      /* nothing to clear */
    }
  }
  void import('./api').then(({ updateLastWorkspace }) =>
    updateLastWorkspace('').catch(() => {}),
  )
}

// The open conversation is remembered across reloads: the recovery banner
// reloads the whole app when the backend comes back, and without this the
// reload silently lands on a fresh "draft" — the next send then creates a
// brand-new conversation, which looks like the app switched chats on its own.
// localStorage only (the DB is the durable copy; a stale id simply misses).
const CONV_KEY = 'agent.conversationId'

export function persistConversationId(id: number | null): void {
  if (typeof localStorage === 'undefined') return
  try {
    if (id === null) localStorage.removeItem(CONV_KEY)
    else localStorage.setItem(CONV_KEY, String(id))
  } catch {
    /* non-persistent storage is fine */
  }
}

/** #893 (part 2): in-flight model-summary requests, keyed by
 *  `${convId}|${model}|${objective}`. A second setObjective for the same
 *  conversation + objective + model while one is pending reuses the
 *  promise instead of firing a duplicate request (CodeRabbit round 1,
 *  PR #905: TodoWrite / row re-seeds re-set the same objective). */
const objectiveSummaryInflight = new Map<string, Promise<void>>()

// The cursor covers the consumed prefix. Only out-of-order arrivals need
// individual entries until the missing events arrive or leave retention.
function advanceTape(cursor: number, ahead: Set<number>) {
  while (ahead.delete(cursor + 1)) cursor++
  return { cursor, ahead }
}

export const useAgent = create<AgentState>((set, get) => ({
  conversationId: null,
  messagesByConv: { draft: [] },
  bufferKey: () => {
    const id = get().conversationId
    return id === null ? 'draft' : String(id)
  },
  statusByConv: {},
  // #1455: conversations whose transcript buffer is a bounded tail window
  // (older rows exist server-side). Set by a windowed history load, cleared
  // when a scroll-up page comes back empty (the oldest row was reached).
  hasMoreByConv: {},
  // #1455 review: the raw persisted rows each buffer was built from -
  // the merge surface for windowed polls and scroll-up pages (see the
  // persistedRowsByConv doc on the interface).
  persistedRowsByConv: {},
  modelCallByConv: {},
  setModelCall: (key, mc) =>
    set((s) => {
      // #1107: the run-event feed calls onModelCall(null) for EVERY
      // non-model_call event (text deltas, thinking chunks, tool
      // progress) - the same-value guard keeps that per-delta hot path
      // from writing the store, the same rule setStatus has since #279.
      const prev = s.modelCallByConv[key]
      if (prev === mc) return s
      if (
        prev !== undefined &&
        mc !== null &&
        prev !== null &&
        prev.provider === mc.provider &&
        prev.model === mc.model
      ) {
        return s
      }
      return { modelCallByConv: { ...s.modelCallByConv, [key]: mc } }
    }),
  draftDestination: null,
  pinDraftDestination: (ws) => set({ draftDestination: ws }),
  clearOrphanedDraftPin: () => {
    if (get().conversationId !== null) return
    set({ draftDestination: null })
  },
  draftScope: null,
  globalModel: '',
  globalEffort: '',
  refreshGlobals: async () => {
    try {
      const c = await getConfig()
      set({ globalModel: c.model || '', globalEffort: c.reasoning_effort || '' })
    } catch {
      /* offline/off-provider: keep the last known defaults */
    }
  },
  setDraftScope: (scope) =>
    set((s) => ({
      draftScope: {
        ...(s.draftScope ?? { model: '', effort: '', subagent_model: '' }),
        ...scope,
      },
    })),
  setStatus: (key, status) =>
    set((s) => {
      const prev = s.statusByConv[key]
      // Issue #279: same-value writes are the per-delta hot path (every text
      // chunk sets 'thinking' again) — a no-op keeps the store silent so
      // subscribers don't re-render on identical state.
      if (prev === status) return s
      // Issue #25: a turn that ends (running -> idle/error) while its chat is
      // NOT on screen leaves a sidebar signal (green bar / red pill). A run
      // watched in its own chat doesn't signal - the transcript IS the
      // signal, and Q4/Q8: no retroactive bar on switch-away. Draft and
      // non-numeric keys have no sidebar row, so they never signal.
      const wasRunning = prev === 'thinking' || prev === 'running-tool'
      const ended = status === 'idle' || status === 'error'
      // Issue #308: key-shape-agnostic. A key is a "sidebar chat" if it is a
      // numeric local chat or a remote device-chat key — both always have a
      // sidebar row. The "is this the chat on screen" check differs by shape:
      // numeric keys compare conversationId, remote keys compare
      // activeRemoteKey. Anything else (draft buffers) has no row to signal.
      const idNum = Number(key)
      const isChatKey = Number.isFinite(idNum) || key.startsWith('remote:')
      const onScreen = Number.isFinite(idNum) ? s.conversationId === idNum : key === s.activeRemoteKey
      // #1375 review round 1: a confirmed run start retires this chat's
      // earlier finish signal - the newest run owns the row, so a
      // re-fire of a background chat must not keep reporting the OLD
      // run's error word while the new run is live. Only a real start
      // (into a running status) clears it; an end never does.
      const starting = status === 'thinking' || status === 'running-tool'
      const staleFinish = isChatKey && starting && (
        s.finishedByConv[key] !== undefined || s.errorByConv[key] != null
      )
      if (staleFinish) {
        const finishedByConv = { ...s.finishedByConv }
        delete finishedByConv[key]
        const errorByConv = { ...s.errorByConv, [key]: null }
        return {
          statusByConv: { ...s.statusByConv, [key]: status },
          ...(s.finishedByConv[key] !== undefined ? { finishedByConv } : {}),
          errorByConv,
        }
      }
      if (wasRunning && ended && isChatKey && !onScreen) {
        return {
          statusByConv: { ...s.statusByConv, [key]: status },
          finishedByConv: { ...s.finishedByConv, [key]: status === 'error' ? 'error' : 'ok' },
        }
      }
      return { statusByConv: { ...s.statusByConv, [key]: status } }
    }),
  finishedByConv: {},
  // Issue #308: the on-screen remote viewer's key; setActiveRemoteKey
  // acknowledges (clears) its finished signal, mirroring setConversationId.
  activeRemoteKey: null,
  setActiveRemoteKey: (key) =>
    set((s) => {
      if (key === null || !(key in s.finishedByConv)) return { activeRemoteKey: key }
      const finishedByConv = { ...s.finishedByConv }
      delete finishedByConv[key]
      return { activeRemoteKey: key, finishedByConv }
    }),
  clearFinished: (key) =>
    set((s) => {
      if (!(key in s.finishedByConv)) return s
      const finishedByConv = { ...s.finishedByConv }
      delete finishedByConv[key]
      return { finishedByConv }
    }),
  errorByConv: {},
  queueEchoByConv: {},
  setQueueEcho: (key, items) =>
    set((s) => ({ queueEchoByConv: { ...s.queueEchoByConv, [key]: items } })),
  steerByConv: {},
  setSteer: (key, on) => set((s) => ({ steerByConv: { ...s.steerByConv, [key]: on } })),
  setError: (key, error) =>
    set((s) => ({ errorByConv: { ...s.errorByConv, [key]: error } })),
  workspace: loadStoredWorkspace(),
  previewPath: null,
  setPreviewPath: (previewPath) => set({ previewPath }),
  lightboxSrc: null,
  setLightboxSrc: (lightboxSrc) => set({ lightboxSrc }),
  questionLaneAt: {},
  pendingQuestions: {},
  // #1245 review round 1 (CodeRabbit minor): the stamp rides EVERY
  // conversation key whose pending-question value actually CHANGED -
  // including a key the functional update REMOVED (the answer handler
  // clears through the functional form, and an unstamped clear let a
  // stale tape read restore the answered question; the stale-read
  // guards read questionLaneAt[convKey], never ''). Unchanged keys
  // keep their timestamps.
  setPendingQuestion: (q) =>
    set((s) => {
      const next = applyPending(s.pendingQuestions, q)
      const now = Date.now()
      const laneAt = { ...s.questionLaneAt }
      const keys = new Set([...Object.keys(s.pendingQuestions), ...Object.keys(next)])
      for (const k of keys) {
        if (s.pendingQuestions[k] !== next[k]) laneAt[k] = now
      }
      return { pendingQuestions: next, questionLaneAt: laneAt }
    }),
  syncTapeQuestion: (action) => {
    if (!action) return
    if (action.op === 'set') {
      set((s) => ({
        questionLaneAt: { ...s.questionLaneAt, [action.convKey]: Date.now() },
        pendingQuestions: applyPending(s.pendingQuestions, {
          callId: action.callId,
          question: action.question,
          options: action.options,
          // #1456: the round rows ride the card when present.
          ...(action.round ? { round: action.round } : {}),
          convKey: action.convKey,
        }),
      }))
    } else {
      set((s) => ({
        questionLaneAt: { ...s.questionLaneAt, [action.convKey]: Date.now() },
        pendingQuestions: applyPending(s.pendingQuestions, (q) =>
          q && q.convKey === action.convKey ? null : q,
        ),
      }))
    }
  },
  pendingApprovals: {},
  setPendingApproval: (a) =>
    set((s) => ({ pendingApprovals: applyPending(s.pendingApprovals, a) })),
  // #1229 review round 16: the gate recovery lane. 'set' is
  // call-id-guarded like the question lane (a newer live card keeps
  // its seat); 'clear' retires only this conversation's card.
  syncTapeGate: (action) => {
    if (!action) return
    if (action.op === 'set-approval') {
      set((s) => {
        const existing = s.pendingApprovals[action.convKey]
        if (existing?.callId === action.callId) return {}
        // #1245 re-review (CodeRabbit, unverified finding): a REPLAYED
        // older gate frame must not overwrite a newer installed card -
        // the call-id guard alone lets an older frame with a different
        // callId replace the newer one. Compare the frames' tape
        // sequences when both are known; a sequence-less install (no
        // tape_seq on the frame) keeps the old behavior. #1245
        // re-review (epoch scoping, this re-review's finding): the
        // comparison is scoped to ONE backend epoch - the sequences
        // restart at 0 in a new backend process, so a defined-and-
        // different epoch always allows the install (the new epoch's
        // gate replaces the stale card); both-undefined keeps today's
        // behavior (legacy cards stay protected).
        if (
          existing &&
          typeof action.tapeSeq === 'number' &&
          typeof existing.tapeSeq === 'number' &&
          action.tapeSeq <= existing.tapeSeq &&
          !(typeof action.epoch === 'string' && action.epoch &&
            typeof existing.tapeEpoch === 'string' && existing.tapeEpoch &&
            action.epoch !== existing.tapeEpoch)
        ) {
          return {}
        }
        return { pendingApprovals: applyPending(s.pendingApprovals, {
          callId: action.callId, tool: action.tool, args: action.args, convKey: action.convKey,
          ...(typeof action.tapeSeq === 'number' ? { tapeSeq: action.tapeSeq } : {}),
          ...(typeof action.epoch === 'string' && action.epoch ? { tapeEpoch: action.epoch } : {}),
        }) }
      })
    } else if (action.op === 'set-plan') {
      set((s) => {
        const existing = s.pendingPlanApprovals[action.convKey]
        if (existing?.callId === action.callId) return {}
        // Same-epoch-scoped sequence guard as the approval lane above
        // (#1245 re-review): reject only within one backend epoch.
        if (
          existing &&
          typeof action.tapeSeq === 'number' &&
          typeof existing.tapeSeq === 'number' &&
          action.tapeSeq <= existing.tapeSeq &&
          !(typeof action.epoch === 'string' && action.epoch &&
            typeof existing.tapeEpoch === 'string' && existing.tapeEpoch &&
            action.epoch !== existing.tapeEpoch)
        ) {
          return {}
        }
        return { pendingPlanApprovals: applyPending(s.pendingPlanApprovals, {
          callId: action.callId, plan: action.plan, convKey: action.convKey,
          ...(typeof action.tapeSeq === 'number' ? { tapeSeq: action.tapeSeq } : {}),
          ...(typeof action.epoch === 'string' && action.epoch ? { tapeEpoch: action.epoch } : {}),
        }) }
      })
    } else {
      set((s) => ({
        pendingApprovals: applyPending(s.pendingApprovals, (a) =>
          a && a.convKey === action.convKey ? null : a,
        ),
        pendingPlanApprovals: applyPending(s.pendingPlanApprovals, (p) =>
          p && p.convKey === action.convKey ? null : p,
        ),
      }))
    }
  },
  pendingPlanApprovals: {},
  setPendingPlanApproval: (p) =>
    set((s) => ({ pendingPlanApprovals: applyPending(s.pendingPlanApprovals, p) })),
  accessMode: 'ask',
  setAccessMode: (m) => set({ accessMode: m }),

  sayInChat: false,
  setSayInChat: (on) => set({ sayInChat: on }),

  contextByConv: {},
  setContext: (convId, tokens, window, model, cost = null, completionTokens = null, spend = null) =>
    set((s) => ({
      contextByConv: {
        ...s.contextByConv,
        [String(convId)]: { tokens, window, model, cost, completionTokens, spend },
      },
    })),

  titleByConv: {},
  setTitle: (convId, title) =>
    set((s) => ({ titleByConv: { ...s.titleByConv, [String(convId)]: title } })),
  manualTitleByConv: {},
  setManualTitle: (convId, title) =>
    set((s) => ({
      titleByConv: { ...s.titleByConv, [String(convId)]: title },
      // #1466 review: the ownership set makes the row reject queued
      // automatic title events even when the backend write race was won.
      manualTitleByConv: { ...s.manualTitleByConv, [String(convId)]: title },
    })),
  objectiveByConv: {},
  objectiveSummaryByConv: {},
  objectiveSummaryOfByConv: {},
  setObjective: (key, objective, opts) => {
    set((s) => {
      // A new objective makes any cached summary STALE (the previous goal's
      // line must not render under the new goal while the fresh call is in
      // flight) — clear it so the cap shows in the gap. Re-setting the SAME
      // objective (the row re-seed at run-end, the TodoWrite refresh) keeps
      // the current line. A blank objective clears it outright. The "of"
      // record is cleared with the line — it only ever describes the line.
      const objectiveByConv = { ...s.objectiveByConv, [key]: objective }
      const same = s.objectiveByConv[key] === objective
      const keep = objective && same
      const objectiveSummaryByConv = keep
        ? s.objectiveSummaryByConv
        : { ...s.objectiveSummaryByConv, [key]: '' }
      // The "of" record only ever describes the displayed line, so it is
      // dropped (not blanked) with the line.
      const objectiveSummaryOfByConv = keep
        ? s.objectiveSummaryOfByConv
        : (() => {
            const next = { ...s.objectiveSummaryOfByConv }
            delete next[key]
            return next
          })()
      return { objectiveByConv, objectiveSummaryByConv, objectiveSummaryOfByConv }
    })
    if (!objective.trim()) return
    // #893 (part 2): fire-and-forget model summary. The overlay shows the
    // deterministic cap until this lands (or keeps it forever on failure —
    // the endpoint never errors, it returns the cap with fallback: true).
    // Only DURABLE conversation objectives are summarized: the draft key
    // and remote buffer keys are ephemeral (a draft's objective is re-homed
    // to the real id at adoption, which re-sets it and fires the call then).
    // The backend rides the conversation row's pinned model.
    const asNumber = Number(key)
    if (key === 'draft' || !Number.isInteger(asNumber)) return
    const model = (opts?.model ?? '').trim()
    // Dedupe (CodeRabbit round 1): a completed summary for this exact
    // objective + model is already displayed — nothing to do. An in-flight
    // request for the same triple is reused (TodoWrite / row re-seeds
    // re-set the same objective every turn).
    if (get().objectiveSummaryOfByConv[key]?.objective === objective &&
        get().objectiveSummaryOfByConv[key]?.model === model) {
      return
    }
    const inflightKey = `${asNumber}|${model}|${objective}`
    const existing = objectiveSummaryInflight.get(inflightKey)
    if (existing) {
      void existing
      return
    }
    const request = summarizeObjectiveText(objective, model, asNumber)
      .then((res) => {
        const line = (res.summary ?? '').trim()
        if (!line) return
        set((s) => {
          // Guard (CodeRabbit round 1): the response is only valid while
          // the objective it was produced for is still the one on screen —
          // an out-of-order completion for an older objective is dropped,
          // as is one that arrives after the objective was blanked.
          if (s.objectiveByConv[key] !== objective) return {}
          return {
            objectiveSummaryByConv: { ...s.objectiveSummaryByConv, [key]: line },
            objectiveSummaryOfByConv: {
              ...s.objectiveSummaryOfByConv,
              [key]: { objective, model },
            },
          }
        })
      })
      .catch(() => {
        // Backend unreachable / non-2xx: the cap stays, and the request is
        // ELIGIBLE FOR RETRY later — no summary was stored, so a re-set of
        // the same objective will fire a fresh call (no dedupe entry).
        // A decorative label never surfaces an error (endpoint posture).
      })
      .finally(() => {
        objectiveSummaryInflight.delete(inflightKey)
      })
    objectiveSummaryInflight.set(inflightKey, request)
    void request
  },
  runLiveByConv: {},
  setRunLive: (key, live) =>
    set((s) => ({
      runLiveByConv: { ...s.runLiveByConv, [key]: live },
    })),
  mirroredAssistantIds: [],
  mirroredOwnerByConv: {},
  // #1182 review round 11: the writer keeps the owner map in sync too -
  // a bare id-list write left the map's entries behind, and the next
  // placeholder in the same conversation copied the stale entry.
  setMirroredAssistantIds: (ids) =>
    set((s) => {
      const kept = new Set(ids)
      const keptOwner: Record<string, string> = {}
      for (const [id, conv] of Object.entries(s.mirroredOwnerByConv)) {
        if (kept.has(id)) keptOwner[id] = conv
      }
      return {
        mirroredAssistantIds: ids,
        mirroredOwnerByConv: keptOwner,
      }
    }),
  todosByConv: {},
  setTodos: (key, todos) =>
    set((s) => ({ todosByConv: { ...s.todosByConv, [key]: todos } })),
  checklistRevisionByConv: {},
  bumpChecklistRevision: (key) =>
    set((s) => ({
      checklistRevisionByConv: {
        ...s.checklistRevisionByConv,
        [key]: (s.checklistRevisionByConv[key] ?? 0) + 1,
      },
    })),

  tapeByConv: {},
  appendTape: (key, chunk) =>
    set((s) => {
      const merged = (s.tapeByConv[key] ?? '') + chunk
      return {
        tapeByConv: {
          ...s.tapeByConv,
          [key]: merged.length > TAPE_CAP ? merged.slice(-TAPE_CAP) : merged,
        },
      }
    }),
  resetTape: (key) =>
    set((s) => {
      if (!(key in s.tapeByConv) && !(key in s.tapeDeliveredSeqs)) return s
      const tapeByConv = { ...s.tapeByConv }
      const tapeDeliveredSeqs = { ...s.tapeDeliveredSeqs }
      delete tapeByConv[key]
      delete tapeDeliveredSeqs[key]
      return { tapeByConv, tapeDeliveredSeqs }
    }),
  tapeDeliveredSeqs: {},
  tapeContiguousSeq: (key) => get().tapeDeliveredSeqs[key]?.cursor ?? 0,
  noteTapeEpoch: (key, epoch) => {
    const all = get().tapeDeliveredSeqs
    const prev = all[key]
    if (!epoch || prev?.epoch === epoch) return false
    const changed = !!prev?.epoch
    const state = changed || !prev ? { cursor: 0, ahead: new Set<number>() } : prev
    set({ tapeDeliveredSeqs: { ...all, [key]: { ...state, epoch } } })
    return changed
  },
  advanceTapeFloor: (key, floor) => {
    const all = get().tapeDeliveredSeqs
    const prev = all[key]
    if (floor <= (prev?.cursor ?? 0)) return
    const ahead = new Set([...(prev?.ahead ?? [])].filter((n) => n > floor))
    set({ tapeDeliveredSeqs: { ...all, [key]: { ...prev, ...advanceTape(floor, ahead) } } })
  },
  claimTapeSeq: (key, seq) => {
    const all = get().tapeDeliveredSeqs
    const prev = all[key]
    const cursor = prev?.cursor ?? 0
    if (!Number.isSafeInteger(seq) || seq <= cursor || prev?.ahead.has(seq)) return false
    const next = advanceTape(cursor, new Set(prev?.ahead).add(seq))
    set({ tapeDeliveredSeqs: { ...all, [key]: { ...prev, ...next } } })
    return true
  },

  // ---- scheduled agents (issue #41) ----
  agents: [],
  agentChatByConv: {},
  refreshAgents: async () => {
    try {
      const { agents } = await listAgents()
      const byConv: Record<string, string> = {}
      for (const a of agents) byConv[String(a.conversation_id)] = a.id
      useAgent.setState({ agents, agentChatByConv: byConv, agentsLoadFailed: false })
      return true
    } catch {
      // #1460 review: report the failure - the poller keeps retrying, but
      // callers with a destructive decision (the delete dialog) must not
      // read a failed lookup as 'no pinned agent'.
      useAgent.setState({ agentsLoadFailed: true })
      return false
    }
  },
  agentsLoadFailed: false,
  agentsToastedThrough: {},
  setAgentsToastedThrough: (agentId, iso) =>
    set((s) => ({ agentsToastedThrough: { ...s.agentsToastedThrough, [agentId]: iso } })),

  toasts: [],
  pushToast: (t) => {
    const id = ++toastSeq
    set((s) => ({ toasts: [...s.toasts.slice(-4), { ...t, id }] }))
  },
  dismissToast: (id) => set((s) => ({ toasts: s.toasts.filter((x) => x.id !== id) })),
  setWorkspace: (ws) => {
    const norm = ws === '.' ? '' : ws
    set({ workspace: norm })
    if (norm) persistWorkspace(norm)
    else clearStoredWorkspace()
  },

  newConversation: () => {
    set((s) => ({
      conversationId: null,
      messagesByConv: { ...s.messagesByConv, draft: [] },
      // #844 follow-up: drop the draft's seeded objective. A draft's first
      // message seeds objectiveByConv['draft'], but leaving it here would make
      // the objective card show the previous conversation's text on a brand-new
      // empty chat (the draft key is reused across new chats). The card must
      // stay empty until the new draft's own first user message arrives.
      objectiveByConv: { ...s.objectiveByConv, draft: '' },
      // The new draft belongs to the workspace selected BEFORE this call:
      // every entry point (sidebar group click, add-workspace flows, the
      // New chat button after setWorkspace) sets s.workspace first, and the
      // first send both files the chat and streams its turn here (#88/#94).
      draftDestination: s.workspace,
      // #51/#76: the fresh draft inherits the CURRENT global defaults —
      // the composer rail's values (they ARE the default since #685: any
      // rail pick in a draft or normal chat moved them here). The sub-agent
      // scope starts empty ('' = sub-agent: auto) — there is no default
      // for it (#383).
      draftScope: { model: get().globalModel, effort: get().globalEffort, subagent_model: '' },
    }))
    persistConversationId(null)
  },

  setConversationId: (id) => {
    persistConversationId(id)
    // Opening a chat acknowledges its sidebar finish signal (issue #25).
    if (id !== null) get().clearFinished(String(id))
    set({ conversationId: id })
  },

  adoptDraft: (id, opts) => {
    set((s) => {
      const draft = s.messagesByConv.draft ?? []
      const rest = { ...s.messagesByConv }
      delete rest.draft
      const cid = String(id)
      // Re-home the DRAFT's live run state alongside its buffer: the first
      // send sets statusByConv.draft = 'thinking' and adoptDraft fires
      // MID-RUN (after createConversation resolves). If the running status
      // stayed under 'draft', statusByConv[cid] stayed unset ('idle') and
      // the next loadHistory poll for cid passed the running-guard and
      // wholesale-replaced the live buffer with lagging DB rows — every
      // unpersisted emission (chat + tool calls) vanished mid-run, and all
      // later deltas targeted an id no longer in the buffer.
      const st = s.statusByConv.draft
      const nextStatus = st
        ? { ...s.statusByConv, draft: undefined, [cid]: st } as typeof s.statusByConv
        : s.statusByConv
      // #895: re-home the draft's durable objective and run-live flag to the
      // real cid, alongside messagesByConv and statusByConv. appendUserMessage
      // seeded objectiveByConv['draft'] on the first send and send() sets
      // runLiveByConv['draft'] at run-start — both fire before adoptDraft
      // re-keys the buffer. Without this, the on-screen objective (keyed on
      // the real cid) would be empty for a draft-born run and the row-seed
      // guard (also keyed on the real cid) would not see the live run.
      const draftObjective = s.objectiveByConv.draft
      const nextObjective =
        draftObjective !== undefined && s.objectiveByConv.draft
          ? { ...s.objectiveByConv, [cid]: s.objectiveByConv.draft, draft: '' }
          : s.objectiveByConv
      const draftLive = s.runLiveByConv.draft
      const nextRunLive = draftLive
        ? ({ ...s.runLiveByConv, [cid]: true, draft: undefined } as typeof s.runLiveByConv)
        : s.runLiveByConv
      return {
        conversationId: opts?.preserveSelection ? s.conversationId : id,
        messagesByConv: {
          ...rest,
          // Merge rather than stomp: nothing should be under a fresh id,
          // but a rematch must never drop messages either way.
          [cid]: [...(rest[cid] ?? []), ...draft],
          draft: [],
        },
        statusByConv: nextStatus,
        objectiveByConv: nextObjective,
        runLiveByConv: nextRunLive,
        // The draft is filed now (#32): the destination card's job is done.
        draftDestination: null,
        // #51/#76: the draft-held model/effort are in the row now.
        draftScope: null,
      }
    })
    if (!opts?.preserveSelection) persistConversationId(id)
  },

  abortByConv: {},
  setAbortController: (key, c) =>
    set((s) => {
      const next = { ...s.abortByConv }
      if (c === null) delete next[key]
      else next[key] = c
      return { abortByConv: next }
    }),

  // ---- buffer mutation helpers ----
  // Every mutation takes an explicit buffer key: the send path captures its
  // target at send time, so a turn streams into its own conversation's
  // buffer even when the user is looking at another one.

  appendUserMessage: (key, text, images, skills, queued = false, attachments) => {
    const id = genId()
    set((s) => {
      const existing = s.messagesByConv[key] ?? []
      const next: Partial<AgentState> = {
        messagesByConv: {
          ...s.messagesByConv,
          [key]: [
            ...existing,
            { id, role: 'user', content: text, images, skills, queued, attachments },
          ],
        },
      }
      // #844 (follow-up): the first user message of a buffer is the durable
      // objective. Seed it here so the objective card shows on a fresh turn
      // before the conversation row's session_goal metadata has loaded. An
      // explicit setObjective (from the loaded row) runs later and still wins.
      if (!existing.some((m) => m.role === 'user') && !s.objectiveByConv[key]) {
        next.objectiveByConv = { ...s.objectiveByConv, [key]: text }
      }
      return next
    })
    return id
  },

  removeMessage: (key, msgId) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).filter((m) => m.id !== msgId),
      },
    }))
  },

  appendAssistantPlaceholder: (key) => {
    const id = genId()
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: [...(s.messagesByConv[key] ?? []), { id, role: 'assistant', content: '' }],
      },
    }))
    return id
  },

  // #1182 review: a say event can arrive FIRST in a mirrored run (say-
  // only output), so the mirror opens the placeholder on the say branch
  // - outside the generic first-live-event block that registers the
  // narration-silence marker. This wrapper opens AND registers in one
  // step, so a say-only mirror never leaves an unmarked row that a
  // later text frame's streaming status could narrate.
  appendMirroredAssistantPlaceholder: (key) => {
    const id = get().appendAssistantPlaceholder(key)
    set((s) => ({
      mirroredAssistantIds: [...s.mirroredAssistantIds, id],
      mirroredOwnerByConv: { ...s.mirroredOwnerByConv, [id]: key },
    }))
    return id
  },
  // #1333 review round 6 (CodeRabbit): the mirror's post-injection emission
  // opener. Same shape as startAssistantEmissionAfterUser, plus the
  // narration-silence marker (appendMirroredAssistantPlaceholder's one-step
  // registration) - the initiating client owns the voice, so a mirrored
  // emission never narrates, exactly like the run's first placeholder.
  appendMirroredAssistantEmissionAfterUser: (key, firstText = '') => {
    const id = genId()
    let started = false
    set((s) => {
      const messages = s.messagesByConv[key] ?? []
      if (messages[messages.length - 1]?.role !== 'user') return s
      started = true
      return {
        messagesByConv: {
          ...s.messagesByConv,
          [key]: [...messages, { id, role: 'assistant', content: firstText }],
        },
        mirroredAssistantIds: [...s.mirroredAssistantIds, id],
        mirroredOwnerByConv: { ...s.mirroredOwnerByConv, [id]: key },
      }
    })
    return started ? id : null
  },


  startAssistantEmissionAfterUser: (key, firstText = '') => {
    const id = genId()
    let started = false
    set((s) => {
      const messages = s.messagesByConv[key] ?? []
      if (messages[messages.length - 1]?.role !== 'user') return s
      started = true
      return {
        messagesByConv: {
          ...s.messagesByConv,
          [key]: [...messages, { id, role: 'assistant', content: firstText }],
        },
      }
    })
    return started ? id : null
  },

  beginGoalIteration: (key, goal) => {
    let nextId: string | null = null
    set((s) => {
      const messages = s.messagesByConv[key] ?? []
      // Only segment if the last row is the current assistant emission —
      // otherwise the goal row would land in the middle of an unrelated row.
      if (messages[messages.length - 1]?.role !== 'assistant') return s
      const goalId = genId()
      nextId = genId()
      return {
        messagesByConv: {
          ...s.messagesByConv,
          [key]: [
            ...messages,
            { id: goalId, role: 'system', content: JSON.stringify({ goal }) },
            { id: nextId, role: 'assistant', content: '' },
          ],
        },
      }
    })
    return nextId
  },

  setSay: (key, msgId, say) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) =>
          m.id === msgId ? { ...m, say } : m,
        ),
      },
    }))
  },

  markQueuedAsNormal: (key, tempId) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) =>
          m.id === tempId ? { ...m, queued: false } : m,
        ),
      },
    }))
  },

  reconcileInjected: (key, tempId, images, skills) => {
    set((s) => {
      const msgs = s.messagesByConv[key] ?? []
      const echo = msgs.find((m) => m.id === tempId)
      if (!echo) return {}
      const patched = msgs.map((m) =>
        m.id === tempId ? { ...m, id: `inj${m.id}`, queued: false, images, skills } : m,
      )
      return { messagesByConv: { ...s.messagesByConv, [key]: patched } }
    })
  },

  dropQueuedEcho: (key, tempId) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).filter((m) => m.id !== tempId),
      },
    }))
  },

  appendRawMessage: (key, msg) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: [...(s.messagesByConv[key] ?? []), msg],
      },
    }))
  },

  trimMirroredPrefix: (key, msgId, length) =>
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => m.id !== msgId ? m : {
          ...m, content: m.content.slice(length),
          toolCalls: m.toolCalls?.map((tool) => ({ ...tool,
            contentOffset: Math.max(0, (tool.contentOffset ?? 0) - length),
          })),
        }),
      },
    })),
  appendTextDelta: (key, msgId, text, beforeSuffix = 0) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId) return m
          if (!beforeSuffix) return { ...m, content: m.content + text }
          const at = m.content.length - beforeSuffix
          return {
            ...m,
            content: m.content.slice(0, at) + text + m.content.slice(at),
            toolCalls: m.toolCalls?.map((tool) => tool.contentOffset !== undefined && tool.contentOffset > at
              ? { ...tool, contentOffset: tool.contentOffset + text.length } : tool),
          }
        }),
      },
    }))
  },

  startToolCall: (key, msgId, callId, name, args) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId) return m
          // One row per call id: gated tools emit tool_start AND
          // approval_request for the same id — an unconditional append
          // left a stuck result-less twin chip on every gated call.
          const id = callId || `t${(m.toolCalls?.length ?? 0) + 1}`
          if ((m.toolCalls ?? []).some((t) => t.id === id)) return m
          return {
            ...m,
            toolCalls: [
              ...(m.toolCalls ?? []),
              {
                id,
                name,
                args,
                startedAt: Date.now(),
                contentOffset: m.content.length,
              },
            ],
          }
        }),
      },
    }))
  },

  finishToolCall: (key, msgId, callId, result, durationMs) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && tcs[i].result === undefined) {
              // #445: prefer the server-measured duration; the client
              // finishedAt/startedAt pair stays the live fallback.
              tcs[i] = {
                ...tcs[i],
                result,
                finishedAt: Date.now(),
                ...(durationMs !== undefined ? { durationMs } : {}),
              }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  appendToolOutput: (key, msgId, callId, chunk) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && tcs[i].result === undefined) {
              const merged = (tcs[i].output ?? '') + chunk
              // Keep only the tail; a chatty build must not grow unbounded.
              const output =
                merged.length > TOOL_OUTPUT_CAP ? merged.slice(-TOOL_OUTPUT_CAP) : merged
              tcs[i] = { ...tcs[i], output }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  splitAtPlanApproval: (key, msgId) => {
    let newId: string | null = null
    set((s) => {
      const msgs = s.messagesByConv[key] ?? []
      const idx = msgs.findIndex((m) => m.id === msgId)
      if (idx === -1) return {}
      // Select the APPROVED exit_plan, not the first: a revision round
      // leaves two calls in this message (revised, then approved), and the
      // first-match lookup split on nothing (the approved result never
      // matched), leaving execution inside the collapsed planning message.
      const call = msgs[idx].toolCalls?.find(
        (t) =>
          ((t.result ?? null) as { decision?: string } | null)?.decision ===
          'approved',
      )
      if (!call) return {}
      const plan = (call.args ?? {}) as { plan?: unknown }
      newId = genId()
      const next = msgs.slice()
      next.splice(idx + 1, 0, {
        id: newId,
        role: 'assistant',
        content: '',
        implementsPlan: typeof plan.plan === 'string' ? plan.plan : undefined,
      })
      return { messagesByConv: { ...s.messagesByConv, [key]: next } }
    })
    return newId
  },

  // ---- sub-agent live state ----
  // All five helpers locate the spawn_agent ToolCall by (msgId, callId) and
  // mutate its subAgent field. Events carry call_id so parallel agents in
  // one parent turn route to the right block.

  startSubAgent: (key, msgId, callId, agentId, agentType, prompt) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && !tcs[i].subAgent) {
              tcs[i] = {
                ...tcs[i],
                contentOffset: m.content.length,
                subAgent: {
                  agentId,
                  agentType,
                  prompt,
                  status: 'running',
                  text: '',
                  preview: '',
                  tools: [],
                  telemetry: `\n▸ spawned ${agentType}    `,
                },
              }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  subAgentTextDelta: (key, msgId, callId, text) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && tcs[i].subAgent) {
              const sa = tcs[i].subAgent!
              const separator = sa.awaitingEmission && sa.text && !sa.text.endsWith('\n') ? '\n' : ''
              const preview = (sa.awaitingEmission ? '' : sa.preview ?? '') + text
              tcs[i] = {
                ...tcs[i],
                subAgent: {
                  ...sa,
                  text: sa.text + separator + text,
                  preview: preview.length > TAPE_CAP ? preview.slice(-TAPE_CAP) : preview,
                  awaitingEmission: false,
                },
              }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  subAgentToolStart: (key, msgId, callId, toolCallId, name, args) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && tcs[i].subAgent) {
              const sa = tcs[i].subAgent!
              const id = toolCallId || `sat${sa.tools.length + 1}`
              if (sa.tools.some((tool) => tool.id === id)) break
              tcs[i] = {
                ...tcs[i],
                subAgent: {
                  ...sa,
                  awaitingEmission: true,
                  tools: [...sa.tools, { id, name, args, startedAt: Date.now() }],
                },
              }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  subAgentToolProgress: (key, msgId, callId, toolCallId, chunk) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id !== callId || !tcs[i].subAgent) continue
            const sa = tcs[i].subAgent!
            const tools = [...sa.tools]
            const j = tools.findIndex(
              (tool) => tool.id === toolCallId && tool.result === undefined,
            )
            if (j !== -1) {
              const merged = (tools[j].output ?? '') + chunk
              tools[j] = {
                ...tools[j],
                output: merged.length > TOOL_OUTPUT_CAP ? merged.slice(-TOOL_OUTPUT_CAP) : merged,
              }
              tcs[i] = { ...tcs[i], subAgent: { ...sa, tools } }
            }
            break
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  subAgentToolResult: (key, msgId, callId, toolCallId, result, durationMs) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && tcs[i].subAgent) {
              const sa = tcs[i].subAgent!
              const tools = [...sa.tools]
              const j = tools.findIndex(
                (tool) => tool.id === toolCallId && tool.result === undefined,
              )
              if (j !== -1) {
                // #445: server-measured duration preferred over the
                // client clock pair (live fallback).
                tools[j] = {
                  ...tools[j],
                  result,
                  finishedAt: Date.now(),
                  ...(durationMs !== undefined ? { durationMs } : {}),
                }
              }
              tcs[i] = { ...tcs[i], subAgent: { ...sa, tools } }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  appendSubAgentTelemetry: (key, msgId, callId, chunk) => {
    if (!chunk) return
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id !== callId || !tcs[i].subAgent) continue
            const sa = tcs[i].subAgent!
            const merged = sa.telemetry + chunk
            const telemetry = merged.length > TAPE_CAP ? merged.slice(-TAPE_CAP) : merged
            tcs[i] = { ...tcs[i], subAgent: { ...sa, telemetry } }
            break
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  finishSubAgent: (key, msgId, callId, status, turns, note, durationMs) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          const tcs = [...m.toolCalls]
          for (let i = tcs.length - 1; i >= 0; i--) {
            if (tcs[i].id === callId && tcs[i].subAgent) {
              const sa = tcs[i].subAgent!
              tcs[i] = {
                ...tcs[i],
                subAgent: {
                  ...sa,
                  status: status as SubAgentRun['status'],
                  turns,
                  note,
                  ...(durationMs !== undefined ? { durationMs } : {}),
                  telemetry:
                    (sa.telemetry + `\n${status === 'completed' ? '✓' : status === 'cancelled' ? '■' : '!'} ${status} · ${turns} turns    `).slice(-TAPE_CAP),
                },
              }
              break
            }
          }
          return { ...m, toolCalls: tcs }
        }),
      },
    }))
  },

  settleSubAgents: (key, msgId) => {
    set((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [key]: (s.messagesByConv[key] ?? []).map((m) => {
          if (m.id !== msgId || !m.toolCalls?.length) return m
          let changed = false
          const tcs = m.toolCalls.map((tc) => {
            if (!tc.subAgent || tc.subAgent.status !== 'running') return tc
            changed = true
            const sa = tc.subAgent
            const tools = sa.tools.map((t) =>
              t.result === undefined ? { ...t, result: null } : t,
            )
            return {
              ...tc,
              // The tool result settles too, so the parent chip shows done.
              result: tc.result ?? {
                status: 'cancelled',
                output: '',
                note: 'run interrupted',
              },
              subAgent: { ...sa, status: 'cancelled' as const, tools },
            }
          })
          return changed ? { ...m, toolCalls: tcs } : m
        }),
      },
    }))
  },

  loadHistory: (convId, rows, opts) =>
    set((s) => {
      const key = String(convId)
      // A live run owns this buffer right now (issue #10): the in-flight
      // message isn't persisted yet, so a wholesale reload would drop it and
      // orphan every later delta. Skip — the live buffer is the truth.
      const st = s.statusByConv[key]
      // #1182 review round 14 (CodeRabbit, "The mirrored reply shows
      // without its triggering prompt during the run"): the running-guard
      // protects the LIVE buffer from a wholesale reload - but a load
      // that CARRIES preserve ids is a MERGE, not a replace: the
      // preserved rows ride across the rebuild, so the live buffer
      // cannot be dropped and every later delta keeps its row. The
      // mirror's mid-run prompt pull is exactly this shape (its first
      // frame opens the placeholder, then the persisted rows - the
      // triggering prompt - merge in beside it). A bare load with no
      // preserve ids and no protected rows still skips: the guard's
      // original protection stays for every wholesale-reload caller.
      // A scheduled viewer may be active before any placeholder exists.
      // An explicit empty list allows that merge, never a local takeover.
      // #1229 review round 5: the guards are independent, and the
      // live-ownership guard fires on ANY merge (preserveIds present).
      // The #1229 terminal reconcile loads while the send's ownership
      // flag is STILL set (the send's finally lifts it only after the
      // reconcile resolves) - without an escape the reconcile's reload
      // would be skipped and the send would settle with the live buffer
      // instead of the persisted rows. `releaseProtected` is that
      // escape: the caller states the run is OVER, so the buffer's
      // live rows are stale by definition and the persisted rows
      // replace them (the marker prune follows).
      if (
        s.runLiveByConv[key] &&
        opts?.preserveIds !== undefined &&
        !opts?.releaseProtected
      ) {
        return {}
      }
      if ((st === 'thinking' || st === 'running-tool') && opts?.preserveIds === undefined) {
        return {}
      }
      // #1455 review (CodeRabbit, "Merge bounded tails without discarding
      // previously loaded rows"): the buffer's raw persisted rows ride
      // across loads. `buildMessages` coalesces emissions and absorbs tool
      // results, so the display ids do not identify every source row -
      // the merge happens on the RAW rows by row id, and the display
      // messages rebuild from the combined rows. A windowed tail poll's
      // rows are a TAIL of the transcript (older rows exist server-side),
      // so they UNION with what the buffer already holds: a tail poll
      // that stops before the window's head must not drop the older rows
      // (the no-shrink objective). An explicit full load (windowed ===
      // false) REPLACES the tracked rows - the caller carries everything.
      // An absent flag (merge callers that do not state the window shape)
      // unions like the windowed shape: dropping rows on a shape the
      // caller did not state would be the same loss. A conversation with
      // no tracked rows yet (live-only buffer) takes the fetched rows
      // alone - nothing older is known.
      const prevPersisted = s.persistedRowsByConv[key]
      let mergedRows = rows
      let persistedRowsChanged = false
      if (prevPersisted && prevPersisted.length > 0) {
        if (opts?.windowed === false) {
          // An explicit full load REPLACES the tracked rows: the caller
          // carries everything the transcript NOW is.
          mergedRows = rows
          persistedRowsChanged = true
        } else {
          // The windowed (and unstated-shape merge) union: the fetched
          // rows merge into what the buffer already holds by row id.
          //
          // #1455 review round 2 (CodeRabbit, "separate mirror-row release
          // from the persisted-row merge"): `releaseProtected` is NOT a
          // replace verdict for the persisted rows. The settle's release
          // is about the MIRRORED rows only - it drops the protection so
          // the persisted rows replace the live tail and the marker prune
          // follows. The terminal pulls are tail-only (getMessagePage), so
          // replacing the tracked rows on a release load dropped the older
          // rows the user scrolled up into - the same no-shrink violation
          // the union path fixes, one branch over. The settle UNIONs like
          // every windowed load; rows the server has truly moved past age
          // out of the window the client holds.
          const byId = new Map<number, StoredMessage>()
          for (const r of prevPersisted) byId.set(r.id, r)
          for (const r of rows) byId.set(r.id, r)
          mergedRows = Array.from(byId.values()).sort((a, b) => a.id - b.id)
          persistedRowsChanged = true
        }
      } else if (rows.length > 0) {
        // First persisted load for this conversation (or the buffer was
        // reset): the fetched rows ARE the tracked rows - without this
        // write the next poll would have nothing to union with.
        persistedRowsChanged = true
      }
      let next = buildMessages(mergedRows)
      // #1217: the persistent fold marker is a local buffer row only - the
      // engine persists the fold as conversation metadata (summary +
      // watermark), never as a message row, so a reload rebuilt the buffer
      // from message rows and the marker vanished. Reconstruct it from the
      // durable metadata when the caller carries it: one marker at the HEAD
      // of the buffer (the fold covers everything at/below the watermark,
      // the rows before it), the SAME id shape the live compaction event
      // appends (`compaction-<watermark>`), and no marker at all when the
      // buffer already carries one (the live row wins - never a duplicate).
      const compMeta = opts?.compaction
      const compWatermark =
        typeof compMeta?.watermark === 'number' && compMeta.watermark > 0
          ? compMeta.watermark
          : null
      if (compWatermark !== null) {
        const markerId = `compaction-${compWatermark}`
        const rebuiltHasMarker = next.some((m) => m.id === markerId)
        // A marker already in the LIVE buffer (this session's compaction
        // event, or a previous reconstruct) carries the phase and the
        // measured size - it wins over the bare reconstruction and rides
        // across the rebuild at the head, never duplicated.
        const liveMarker = rebuiltHasMarker
          ? null
          : (s.messagesByConv[key] ?? []).find((m) => m.id === markerId) ?? null
        if (liveMarker) {
          next = [liveMarker, ...next.filter((m) => m.id !== markerId)]
        } else if (!rebuiltHasMarker) {
          next = [
            {
              id: markerId,
              role: 'system' as const,
              content: JSON.stringify({
                compaction: {
                  phase: '',
                  prompt_tokens: null,
                  watermark: compWatermark,
                },
              }),
            },
            ...next,
          ]
        }
      }
      // #1182 review round 11 (CodeRabbit, "Preserve the current
      // placeholder when tape reports a live run"): the reconnect
      // reconcile's live branch carries the conversation's mirrored
      // placeholder ids across the rebuild. A `running:true` snapshot
      // used to replace the buffer wholesale even for a mirror whose
      // status was still idle (a say-first run): the placeholder was
      // dropped, curId pointed at a removed row, and every later text
      // and tool update was silently lost. The preserved rows are
      // appended after the persisted ones, in their previous order -
      // the mirror's tail stays the tail until the run settles and the
      // terminal reconcile replaces the buffer with the persisted rows.
      // Everything downstream (the marker prune, the reuse pass) reads
      // `next`, so the preserved rows flow through it unchanged.
      const preserveIds = opts?.preserveIds
      // #1182 review round 14 (CodeRabbit, "Preserve live mirrored rows
      // when the sidebar reloads history"): the running-guard above
      // keys on the LOCAL status, and a say-first mirror sits at idle -
      // an ordinary sidebar history load replaces the buffer, drops the
      // marked placeholder, and every later text frame targets a removed
      // id (appendTextDelta finds no row, the update is lost). The
      // conversation's MARKED mirrored rows are protected on EVERY
      // rebuild: the marker is the protection signal (the mirror owns
      // them until the run settles), so they ride across the merge no
      // matter which path triggered the load. The terminal reconcile
      // releases the protection the way it does today - its own
      // loadHistory lands the persisted rows and the marker prune
      // follows.
      const ownerNow = s.mirroredOwnerByConv
      // #1182 review round 14 (CodeRabbit, "Preserve live mirrored rows
      // when the sidebar reloads history"): the running-guard above
      // keys on the LOCAL status, and a say-first mirror sits at idle -
      // an ordinary sidebar history load replaces the buffer, drops the
      // marked placeholder, and every later text frame targets a removed
      // id (appendTextDelta finds no row, the update is lost). The
      // conversation's MARKED mirrored rows are protected across the
      // rebuild - but ONLY while the conversation's run is actually
      // live: a settled conversation (idle status, no live mirror
      // flag) carries no protected rows, so the terminal settle's own
      // history load prunes the marker the way it always did. A live
      // mirror keeps its tail until the run settles; the terminal
      // reconcile releases the markers itself before its load.
      // #1182 review round 14 (CodeRabbit, "Preserve live mirrored rows
      // when the sidebar reloads history"): the running-guard above
      // keys on the LOCAL status, and a say-first mirror sits at idle -
      // an ordinary sidebar history load replaces the buffer, drops the
      // marked placeholder, and every later text frame targets a removed
      // id (appendTextDelta finds no row, the update is lost). The
      // conversation's MARKED mirrored rows are protected across the
      // rebuild. The release condition is the load's own verdict, not
      // the local status: `releaseProtected` is the terminal reconcile's
      // load (the run settled - the persisted rows replace the mirrored
      // tail and the marker prune follows); a plain reload of the SAME
      // conversation whose rebuilt rows carry NONE of the conversation's
      // marked ids is the settled-and-cleared shape (the mirror's tail
      // is gone for good - the prune follows). A delayed foreign load,
      // a poll with real rows, and a say-first mid-run load (rows present
      // but not the marked ones yet) all keep the protection.
      const protectedIds = (() => {
        const marked = s.mirroredAssistantIds.filter((id) => ownerNow[id] === key)
        if (marked.length === 0) return []
        // The settled-and-cleared shape: the rebuilt rows carry NONE of
        // the conversation's marked ids AND the conversation holds no
        // live stream - the mirror's tail is gone for good (the run
        // settled; the terminal frame's load is this very shape).
        // Anything else - a foreign load, a poll with real rows, a
        // say-first mid-run load - keeps the protection.
        // The mirror's terminal verdict releases the protection: its
        // settle loads carry `releaseProtected` (the run ended - the
        // persisted rows replace the mirrored tail, the prune follows).
        // Every other load keeps the protection: the local status says
        // nothing (a say-first mirror sits idle), and a delayed foreign
        // load or a mid-run poll must not drop the live tail.
        if (opts?.releaseProtected) return [] as string[]
        return marked
      })()
      const allPreserveIds =
        preserveIds && preserveIds.length > 0
          ? Array.from(new Set([...preserveIds, ...protectedIds]))
          : protectedIds
      if (allPreserveIds.length > 0) {
        const prevBuf = s.messagesByConv[key] ?? []
        const preserved = prevBuf.filter((m) => allPreserveIds.includes(m.id))
        if (preserved.length > 0) {
          const nextIdSet = new Set(next.map((m) => m.id))
          next = [
            ...next,
            ...preserved.filter((m) => !nextIdSet.has(m.id)),
          ]
        }
      }
      // #1107: the agent live-follow poll re-pulls the whole transcript every
      // 2.5 s and loadHistory used to hand MessageView a fresh object per
      // message - memo could never hit, so every message re-rendered per
      // poll. Rebuild the array, but reuse each previous message object
      // whose rebuilt counterpart is deep-equal to it: an unchanged
      // message keeps its identity (memoised MessageViews skip their
      // re-render) even when a later message changed; the array itself is
      // new only when at least one object changed.
      const prev = s.messagesByConv[key]
      // #1182: a loadHistory rebuild REPLACES the conversation's buffer
      // with the persisted rows, so any mirror-owned id absent from the
      // rebuilt rows is stale (the run's terminal frame already
      // settled it); prune it so the narration-silence marker never
      // outlives the mirrored rows.
      //
      // A marker survives while its row is still in the rebuilt buffer
      // OR in the previous one: a foreign conversation's delayed
      // history response (rows that never contain this conversation's
      // in-flight placeholder ids) must NOT drop the marker of a run
      // that is still mirroring - the previous buffer carries the
      // mirrored row until this conversation's own rebuild replaces
      // it, and only then is the marker stale.
      // #1182 review: the prune is SCOPED to the conversation being
      // loaded. The old global filter dropped EVERY mirrored id the
      // rebuilt rows did not contain - including the ids of OTHER
      // conversations that are mirroring a run right now. A delayed
      // history response for conversation A (its rows never contain
      // conversation B's in-flight placeholder ids) then stripped B's
      // narration-silence marker, and ChatPanel's effects - armed by
      // B's streaming status - could speak B's briefing. A marker is
      // only stale when the conversation THAT OWNS it rebuilt its own
      // buffer without the id; foreign loads keep it.
      const nextIds = new Set(next.map((m) => m.id))
      const owner = s.mirroredOwnerByConv
      // #1182 review round 11 (CodeRabbit): BOTH collections are pruned
      // from the SAME retained-id set. The old owner loop iterated only
      // the ids that SURVIVED the mirroredAssistantIds filter, so an id
      // dropped there was never visited in the owner map - its entry
      // outlived the placeholder, and every later placeholder in this
      // conversation copied the stale entry again. One predicate, one
      // pass: an id is kept when another conversation owns it, or this
      // conversation's rebuilt rows still carry it.
      const keptMirrored = s.mirroredAssistantIds.filter(
        (id) => owner[id] !== key || nextIds.has(id),
      )
      const mirroredPatch: Partial<AgentState> = {}
      if (keptMirrored.length !== s.mirroredAssistantIds.length) {
        mirroredPatch.mirroredAssistantIds = keptMirrored
      }
      const keptMirroredSet = new Set(keptMirrored)
      const keptOwner: Record<string, string> = {}
      let ownerChanged = false
      for (const [id, conv] of Object.entries(owner)) {
        if (keptMirroredSet.has(id)) {
          keptOwner[id] = conv
        } else if (conv === key) {
          ownerChanged = true // this conv's placeholder left the buffer
        }
      }
      if (Object.keys(keptOwner).length !== Object.keys(owner).length
          || ownerChanged) {
        mirroredPatch.mirroredOwnerByConv = keptOwner
      }
      if (!prev) {
        const patch: Partial<AgentState> = {
          messagesByConv: { ...s.messagesByConv, [key]: next },
          ...mirroredPatch,
        }
        if (persistedRowsChanged) {
          patch.persistedRowsByConv = { ...s.persistedRowsByConv, [key]: mergedRows }
        }
        // #1455: a windowed tail load marks the buffer as "older rows
        // exist"; an explicit full load (windowed === false) clears any
        // stale mark. An absent flag leaves the mark untouched.
        if (opts?.windowed) {
          patch.hasMoreByConv = { ...s.hasMoreByConv, [key]: true }
        } else if (opts?.windowed === false && s.hasMoreByConv[key]) {
          patch.hasMoreByConv = { ...s.hasMoreByConv, [key]: false }
        }
        return patch
      }
      // Reuse by id: when a row is appended or a coalesced block grows, the
      // messages whose content did not change keep their object identity
      // anyway - only the changed/new ones get fresh objects. When nothing
      // changed at all the previous array reference is kept (no write).
      const prevById = new Map(prev.map((m) => [m.id, m]))
      let changed = false
      const reused = next.map((m) => {
        const old = prevById.get(m.id)
        if (old && deepEqualMessage(old, m)) return old
        changed = true
        if (!old) return m
        // #1165: the rebuild does not know the live-only fields (say
        // #66, queued #7, implementsPlan) - carrying the old object
        // across the replacement keeps a mid-run briefing or a queue
        // echo from vanishing when a poll lands with changed row
        // content. A truthy field on the rebuilt row (e.g. a
        // persisted say) always wins over the live one.
        const patched = { ...m }
        if (old.say && !patched.say) patched.say = old.say
        if (old.queued && patched.queued === undefined) patched.queued = old.queued
        if (old.implementsPlan && !patched.implementsPlan) patched.implementsPlan = old.implementsPlan
        return patched
      })
      if (!changed && prev.length === next.length) {
        // #1455: a windowed tail load re-arms the "older rows exist" mark
        // even when nothing changed (the buffer was already the same tail);
        // an explicit full load (windowed === false) clears a stale mark.
        // An ABSENT flag (merge callers that do not state the window shape)
        // leaves the mark untouched.
        const patch: Partial<AgentState> = { ...mirroredPatch }
        if (persistedRowsChanged) {
          patch.persistedRowsByConv = { ...s.persistedRowsByConv, [key]: mergedRows }
        }
        if (opts?.windowed && !s.hasMoreByConv[key]) {
          patch.hasMoreByConv = { ...s.hasMoreByConv, [key]: true }
          return patch
        }
        if (opts?.windowed === false && s.hasMoreByConv[key]) {
          patch.hasMoreByConv = { ...s.hasMoreByConv, [key]: false }
          return patch
        }
        return patch
      }
      {
        const patch: Partial<AgentState> = {
          messagesByConv: { ...s.messagesByConv, [key]: reused },
          ...mirroredPatch,
        }
        if (persistedRowsChanged) {
          patch.persistedRowsByConv = { ...s.persistedRowsByConv, [key]: mergedRows }
        }
        if (opts?.windowed) {
          patch.hasMoreByConv = { ...s.hasMoreByConv, [key]: true }
        } else if (opts?.windowed === false && s.hasMoreByConv[key]) {
          patch.hasMoreByConv = { ...s.hasMoreByConv, [key]: false }
        }
        return patch
      }
    }),

  // #1455: prepend one older page (the scroll-up cursor result) to the
  // conversation's window. The page rows are ASC and older than every
  // persisted row the buffer holds (the cursor is the oldest row id in
  // the window); the merge is by display id (`db<row id>`): a row already
  // in the buffer is not duplicated, and live-only rows (ids `m*`, the
  // fold marker `compaction-*`) are never in a persisted page - the page
  // lands at the HEAD, the fold marker (if any) stays first because it
  // only exists after a full load whose watermark covers everything.
  prependHistory: (convId, rows, hasMore) =>
    set((s) => {
      const key = String(convId)
      const prev = s.messagesByConv[key] ?? []
      // #1455 review (CodeRabbit, "Reconcile raw rows before building
      // display messages"): the merge happens on the RAW persisted rows
      // by row id FIRST - a per-page buildMessages duplicates coalesced
      // assistant emissions (the overlap re-emits what the buffer's block
      // already absorbed) and leaves a tool result rendered orphan when
      // its assistant caller lands in an older page. The page rows and
      // the buffer's tracked rows merge by id, the display messages
      // rebuild from the combined rows, and the fold marker + live-only
      // rows stay separate.
      const prevPersisted = s.persistedRowsByConv[key]
      if (!prevPersisted || prevPersisted.length === 0) {
        // The buffer's persisted rows are unknown (a live-only buffer):
        // nothing to reconcile against - the page rows are the window.
        const built = buildMessages(rows)
        const head = prev.findIndex((m) => !m.id.startsWith('compaction-'))
        const marker = head > 0 ? prev.slice(0, head) : null
        const rest = marker ? prev.slice(head) : prev
        const seen = new Set(rest.map((m) => m.id))
        const fresh = built.filter((m) => !seen.has(m.id))
        if (fresh.length === 0 && !hasMore) {
          if (!s.hasMoreByConv[key]) return {}
          return {
            hasMoreByConv: { ...s.hasMoreByConv, [key]: false },
            persistedRowsByConv: { ...s.persistedRowsByConv, [key]: rows },
          }
        }
        const next = marker ? [...marker, ...fresh, ...rest] : [...fresh, ...rest]
        return {
          messagesByConv: { ...s.messagesByConv, [key]: next },
          hasMoreByConv: { ...s.hasMoreByConv, [key]: hasMore },
          persistedRowsByConv: { ...s.persistedRowsByConv, [key]: rows },
        }
      }
      // The marker sits at the head (reconstructed or live); the page's
      // rows are older than the window's oldest persisted row.
      const head = prev.findIndex((m) => !m.id.startsWith('compaction-'))
      const marker = head > 0 ? prev.slice(0, head) : null
      const byId = new Map<number, StoredMessage>()
      for (const r of prevPersisted) byId.set(r.id, r)
      for (const r of rows) byId.set(r.id, r)
      const merged = Array.from(byId.values()).sort((a, b) => a.id - b.id)
      // Live-only rows (ids `m*`) and the marker are not persisted rows:
      // they ride across the rebuild - the marker at the head, the live
      // rows after the rebuilt persisted rows (their previous position).
      const markerRowsOut = marker ?? []
      const liveRows = prev.filter(
        (m) => !m.id.startsWith('compaction-') && !m.id.startsWith('db'),
      )
      const built = buildMessages(merged)
      if (built.length === 0 && !hasMore) {
        // Nothing persisted AND the oldest row was reached: only the mark
        // clears (a live-only buffer keeps its rows).
        if (!s.hasMoreByConv[key] && liveRows.length === 0 && markerRowsOut.length === 0) {
          return {}
        }
        return { hasMoreByConv: { ...s.hasMoreByConv, [key]: hasMore } }
      }
      const next = [...markerRowsOut, ...built, ...liveRows]
      return {
        messagesByConv: { ...s.messagesByConv, [key]: next },
        hasMoreByConv: { ...s.hasMoreByConv, [key]: hasMore },
        persistedRowsByConv: { ...s.persistedRowsByConv, [key]: merged },
      }
    }),
}))

/**
 * Which workspace a send files its conversation into (#134): an explicit
 * target (PTT captures its own at release) wins, then a draft's pinned
 * destination (the destination card's Change… / + add-workspace pick), then
 * the active workspace. 0376bee dropped the pin read for click-sends, so a
 * chat filed under whichever workspace was selected before the pick.
 *
 * The async sibling resolveSendTargetAsync covers hand-off sends (#460):
 * an empty target workspace resolves the conversation's OWN row.
 */
export function resolveSendTarget(
  target: { workspace: string } | undefined,
  conversationId: number | null,
  draftDestination: string | null,
  workspace: string,
): string {
  if (target) return target.workspace
  return (conversationId === null ? draftDestination : null) ?? workspace
}

/**
 * Async workspace resolution for hand-off sends (#460): a target with an
 * empty workspace means the conversation's OWN row is authoritative. A
 * cache hit resolves immediately; a miss fetches the row and awaits it —
 * a drained turn must never stream against the active workspace on a
 * guess (CodeRabbit major on #721: the fire-and-forget backfill never
 * reached the in-flight turn). Callers are already async.
 */
export async function resolveSendTargetAsync(
  target: { conversationId?: number | null; workspace: string } | undefined,
  conversationId: number | null,
  draftDestination: string | null,
  workspace: string,
): Promise<string> {
  if (target && !target.workspace && conversationId !== null) {
    const key = String(conversationId)
    const cached = convWorkspaceCache.get(key)
    if (cached !== undefined) return cached
    try {
      // Bounded lookup (CodeRabbit major on a1d0199): a stalled request
      // must never park the drain — queued sends and echo clearing hang
      // behind this await. On timeout the active workspace carries the
      // call; the agent endpoint re-resolves the authoritative workspace
      // from its own conversation row for the turn regardless.
      const row = await Promise.race([
        getConversation(conversationId),
        new Promise<never>((_, reject) => {
          const timer = setTimeout(() => reject(new Error('conversation row lookup timed out')), 4000)
          ;(timer as unknown as { unref?: () => void }).unref?.()
        }),
      ])
      const ws = row.workspace ?? ''
      convWorkspaceCache.set(key, ws)
      return ws
    } catch {
      return workspace
    }
  }
  return resolveSendTarget(target, conversationId, draftDestination, workspace)
}

/** Conversation id -> workspace, fed by the sidebar's conversation loads,
 *  the move dialog's onDone, and resolveSendTargetAsync misses, so a #460
 *  drain resolves the conversation's own workspace without a fetch in the
 *  common case. */
export const convWorkspaceCache = new Map<string, string>()

/**
 * The on-screen conversation's run status — the replacement for the old
 * single global `status` now that several chats can run at once (issue #10).
 */
export function useStatus(): AgentStatus {
  const key = useAgent(
    (s) => (s.conversationId === null ? 'draft' : String(s.conversationId)),
  )
  return useAgent((s) => s.statusByConv[key] ?? 'idle')
}

/** The on-screen conversation's last stream/failed-send error, if any. */
export function useError(): string | null {
  const key = useAgent(
    (s) => (s.conversationId === null ? 'draft' : String(s.conversationId)),
  )
  return useAgent((s) => s.errorByConv[key] ?? null)
}

/** Id of the last assistant message in a buffer — after a plan-approval
 *  split, turn-end writes ([stopped], sub-agent settle) belong to the tail,
 *  not the id captured at send time. */
export function lastAssistantId(key: string): string | null {
  const msgs = useAgent.getState().messagesByConv[key] ?? []
  for (let i = msgs.length - 1; i >= 0; i--) {
    if (msgs[i].role === 'assistant') return msgs[i].id
  }
  return null
}

/**
 * Build a rendered message list from persisted rows. Tool rows carry one
 * result each, linked to their call by tool_call_id (the call name is
 * duplicated in tool_calls[0].name). Results merge into the owning assistant
 * turn's calls so a reloaded turn renders exactly like a finished live turn:
 * one collapsed trace, results inside it - not a second wall of tool blocks.
 *
 * Issue #17: one turn renders as ONE assistant block. Each model call's row
 * is an emission; emissions join with single line feeds (live parity) and
 * their tool calls pool into the block's trace. A message stays open across
 * emissions until a user row (or a plan-approval boundary) closes it.
 */
/**
 * Deep-equality for the #1107 history-reuse check. buildMessages output is
 * plain JSON-shaped data (no live-only fields like startedAt), so a generic
 * structural compare is safe at transcript sizes.
 */
function deepEqualMessage(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (a === null || b === null) return a === b
  if (typeof a !== 'object' || typeof b !== 'object') return a === b
  if (Array.isArray(a) !== Array.isArray(b)) return false
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((v, i) => deepEqualMessage(v, b[i]))
  }
  const ka = Object.keys(a as Record<string, unknown>)
  const kb = Object.keys(b as Record<string, unknown>)
  return (
    ka.length === kb.length &&
    ka.every((k) =>
      deepEqualMessage((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]),
    )
  )
}

export function buildMessages(
  rows: Parameters<AgentState['loadHistory']>[1],
): ChatMessage[] {
  const resultById = new Map<string, unknown>()
  const nameById = new Map<string, string>()
  // #445: server-measured duration per tool row (undefined = never
  // finished / pre-#445 row; renders open-ended, not as 0.0s).
  const durationById = new Map<string, number | undefined>()
  const subAgentById = new Map<string, SubAgentRun>()
  // Ids that a persisted assistant tool_calls row actually called. UI rows
  // (git commands run from the strip) carry a result but have no assistant
  // caller — they must render standalone, not be treated as absorbed.
  const calledIds = new Set<string>()
  for (const r of rows) {
    if (r.role === 'assistant' && r.tool_calls?.length) {
      for (const c of r.tool_calls) if (c.id) calledIds.add(c.id)
    }
    if (r.role !== 'tool') continue
    const id = r.tool_call_id ?? r.tool_calls?.[0]?.id ?? ''
    if (!id) continue
    resultById.set(id, safeParse(r.content))
    durationById.set(id, r.duration_ms ?? undefined)
    const tc = r.tool_calls?.[0]
    const name =
      tc?.function?.name ?? (tc as { name?: string } | undefined)?.name
    if (name) nameById.set(id, name)
    // Rehydrate a spawn_agent run snapshot into the same live shape the
    // stream builds, so a reloaded turn renders the nested transcript.
    const snap = r.sub_agent_transcript
    if (name === 'spawn_agent' && snap && typeof snap === 'object') {
      const entries = Array.isArray(snap.transcript) ? snap.transcript : []
      let text = ''
      let preview = ''
      const tools: SubAgentRun['tools'] = []
      for (const e of entries) {
        if (e.role === 'assistant' && typeof e.content === 'string') {
          text += (text ? '\n' : '') + e.content
          preview = e.content
        } else if (e.role === 'tool' && e.name) {
          tools.push({
            id: e.tool_call_id ?? `sat${tools.length + 1}`,
            name: e.name,
            args: e.args,
            result: safeParse(e.content),
            ...(typeof e.duration_ms === 'number'
              ? { durationMs: e.duration_ms }
              : {}),
          })
        }
      }
      subAgentById.set(id, {
        agentId: 0,
        agentType: snap.agent_type ?? 'sub-agent',
        prompt: '',
        status: (snap.status as SubAgentRun['status']) ?? 'completed',
        text,
        preview,
        tools,
        telemetry: '',
        turns: snap.turns,
        note: snap.note,
        ...(typeof r.duration_ms === 'number'
          ? { durationMs: r.duration_ms }
          : {}),
      })
    }
  }

  const out: ChatMessage[] = []
  // Issue #17 coalescing: an assistant turn block stays open across model
  // calls until a user/system row (or a rendered standalone tool row) closes
  // it. Emissions join with a single line feed (live parity); each call's
  // tool calls pool into the block's trace. Plan-approval boundaries force
  // a split (the plan message folds to a one-line header).
  let open: ChatMessage | null = null
  // #1386 review: per-block record of the SOURCE rows pooled into it - the
  // block's first row, each coalesced emission's row after, with the offset
  // where each emission's text starts in the block content. The remote
  // transcript edit splits a block's (edited) text back onto these rows, so
  // the commit serializes rows, not display messages.
  const pooledRows = new Map<ChatMessage, { rowId: number; offset: number }[]>()
  const closeOpen = () => {
    open = null
  }
  /** Append an emission's text (+ images) to the open block, or open a new
   *  one when forced (plan boundary) or none is open. */
  const coalesce = (r: (typeof rows)[number], calls?: ChatMessage['toolCalls']) => {
    if (!open) {
      out.push({
        id: `db${r.id}`,
        role: 'assistant',
        content: r.content,
        images: r.images ?? undefined,
        // #226: the row's persisted briefing rides along; coalescing keeps
        // the LAST emission's line (what the voice actually said last).
        ...(r.say ? { say: r.say } : {}),
        // #1386 review: the attribution flag rides WITH its line - a saved
        // edit must not re-label a fallback briefing as model-authored.
        ...(r.say ? { sayIsFallback: r.say_is_fallback === 1 ? true : r.say_is_fallback === 0 ? false : null } : {}),
        // Issue #63: stamp where each call sits in the block's text so
        // answered ask_user cards reload in chronological order (a call
        // follows its emission's text, so the offset is end-of-emission).
        toolCalls: calls?.map((c) => ({ ...c, contentOffset: (r.content ?? '').length })),
        implementsPlan: pendingPlanText !== null ? pendingPlanText : undefined,
      })
      open = out[out.length - 1]
      pooledRows.set(open, [{ rowId: r.id, offset: 0 }])
      return
    }
    // #1386 review (round 7): the offset is decided BEFORE the join, not
    // after - an empty open row joined with a non-empty emission inserts no
    // separator, so the emission starts at 0, not 1. (Post-join, an
    // 'empty' open row looks non-empty and would record a phantom offset,
    // and the edit split would then shift a character between rows.)
    const hadContent = open.content !== ''
    const offset = hadContent ? open.content.length + 1 : 0
    open.content = hadContent ? `${open.content}\n${r.content}` : r.content
    // #1386 review: a joined emission's text starts after the separator
    // - record it for the edit write-back split.
    pooledRows.get(open)?.push({ rowId: r.id, offset })
    // #226: coalescing keeps the LAST emission's briefing — the voice's
    // final word for the block.
    if (r.say) {
      open.say = r.say
      open.sayIsFallback = r.say_is_fallback === 1 ? true : r.say_is_fallback === 0 ? false : null
    }
    if (calls?.length) {
      const at = open.content ? offset + (r.content ?? '').length : offset
      open.toolCalls = [
        ...(open.toolCalls ?? []),
        ...calls.map((c) => ({ ...c, contentOffset: at })),
      ]
    }
    if (r.images?.length) open.images = [...(open.images ?? []), ...r.images]
  }
  // Plan-approval boundary: when an assistant row carries an exit_plan call
  // whose persisted result says approved, the NEXT assistant row (the rest
  // of the same turn) implements that plan — flag it so it renders with the
  // plan header, mirroring the live splitAtPlanApproval behavior.
  let pendingPlanText: string | null = null
  for (const r of rows) {
    if (r.role === 'tool') {
      const id = r.tool_call_id ?? r.tool_calls?.[0]?.id ?? ''
      // Already absorbed into the assistant turn's trace; render
      // standalone only when orphaned (no matching call row) — e.g. the
      // git commands the user ran from the status strip. An absorbed row
      // leaves the block open (its tools belong to this turn's trace).
      if (id && resultById.has(id) && calledIds.has(id)) continue
      closeOpen()
      out.push({
        id: `db${r.id}`,
        role: 'tool',
        content: r.content,
        images: r.images ?? undefined,
        toolCalls: [
          {
            id,
            name: nameById.get(id) ?? 'tool',
            args: undefined,
            result: safeParse(r.content),
            // #445: undefined for never-finished calls (open-ended).
            ...(id ? { durationMs: durationById.get(id) } : {}),
          },
        ],
      })
      continue
    }
    if (r.role === 'assistant' && r.tool_calls?.length) {
      const calls = r.tool_calls.map((c, i) => ({
        id: c.id ?? `t${r.id}-${i}`,
        name: c.function?.name ?? nameById.get(c.id ?? '') ?? 'tool',
        args: safeParse(c.function?.arguments),
        result: c.id ? resultById.get(c.id) : undefined,
        ...(c.id && subAgentById.has(c.id)
          ? { subAgent: subAgentById.get(c.id) }
          : {}),
        // #445: reloaded calls keep the server-measured duration
        // (undefined for never-finished calls and pre-#445 rows).
        ...(c.id ? { durationMs: durationById.get(c.id) } : {}),
        contentOffset: open?.content.length ?? (r.content ?? '').length,
      }))
      // A plan boundary always opens a fresh block; close the old one.
      if (pendingPlanText !== null) closeOpen()
      coalesce(r, calls)
      pendingPlanText = null
      for (const c of calls) {
        if (c.name !== 'exit_plan') continue
        const decision = (c.result ?? {}) as { decision?: string }
        const plan = (c.args ?? {}) as { plan?: unknown }
        if (decision.decision === 'approved' && typeof plan.plan === 'string') {
          pendingPlanText = plan.plan
        }
      }
      continue
    }
    if (r.role === 'assistant') {
      if (pendingPlanText !== null) closeOpen()
      coalesce(r)
      pendingPlanText = null
      continue
    }
    // User/system rows close the open turn block.
    closeOpen()
    out.push({
      id: `db${r.id}`,
      role: r.role as Role,
      content: r.content,
      images: r.images ?? undefined,
      // Structured attachments (#142): chips render from the row's own data.
      attachments: (r as { attachments?: ChatMessage['attachments'] }).attachments ?? undefined,
      // #198: structural tag (scheduled fire's effective-prompt row).
      meta: (r as { meta?: ChatMessage['meta'] }).meta ?? undefined,
    })
  }
  // #1386 review: publish the pooled-row map on each coalesced block.
  // The remote edit dialog renders one textarea PER pooled row and
  // commits each row's edited text to its own row - editing one
  // emission can never shift text between rows (the old scheme split
  // the edited block text at the ORIGINAL offsets, so a length change
  // moved characters across the boundary).
  for (const message of out) {
    const pooled = pooledRows.get(message)
    if (pooled && pooled.length > 1) {
      message.emissionOffsets = pooled.map((p) => p.offset)
      message.emissionRowIds = pooled.map((p) => p.rowId)
    }
  }
  return out
}

function safeParse(s?: string): unknown {
  if (!s) return undefined
  try {
    return JSON.parse(s)
  } catch {
    return s
  }
}
