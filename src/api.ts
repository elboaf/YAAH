// Detect the Tauri webview via its IPC internals — the origin alone is not
// reliable: macOS uses tauri:// but Windows/Linux use http://tauri.localhost,
// which looks like a normal http origin to a naive protocol check.
export const IS_TAURI =
  typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window
export const BASE = IS_TAURI ? 'http://127.0.0.1:8765' : ''

// #988 invariant: a LAN-hosted page (served by the backend's second
// listener) is same-origin like dev, so BASE '' is already correct for
// it; the pairing token rides every request via the boot fetch wrapper
// in lanPairGate.tsx, and image URLs append the query form below
// (lanSession.lanTokenQuery - the ONE source of truth for the LAN check
// and the token store, in-memory fallback included).
// Never point BASE at the loopback API from a browser page - the browser
// cannot reach the desktop's 127.0.0.1.
import { lanTokenQuery as _lanTokenQuery } from './lanSession'
const lanTokenQuery = () => _lanTokenQuery()

// #988 invariant: a LAN-hosted page (served by the backend's second
// listener) is same-origin like dev, so BASE '' is already correct for
// it; the pairing token rides every request via the boot fetch wrapper
// in lanPairGate.tsx. Never point BASE at the loopback API from a
// browser page - the browser cannot reach the desktop's 127.0.0.1.
const url = (p: string) => `${BASE}${p}`

// Listen for backend lifecycle events reported by the Tauri shell
// (supervisor thread: down | up | error).
export let backendStartupError: string | null = null
if (typeof window !== 'undefined') {
  window.addEventListener('backend-status', (e) => {
    const { status, message } = (e as CustomEvent<{ status?: string; message?: string }>).detail
    if (status === 'error') backendStartupError = message ?? 'backend failed to start'
  })
}

/** Fire the UI-wide "backend unreachable" signal used by the recovery banner. */
export function signalBackendDown() {
  window.dispatchEvent(new CustomEvent('backend-down'))
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(url(path), {
      headers: { 'Content-Type': 'application/json' },
      ...init,
    })
  } catch (e) {
    // Network-level failure (ECONNREFUSED etc.) means the backend process
    // is down; the Tauri supervisor respawns it and the banner reloads the
    // app once /api/health answers again.
    if ((e as Error).name === 'AbortError') throw e
    signalBackendDown()
    throw new Error(`Backend is unreachable (restarting): ${url(path)}`)
  }
  const text = await res.text()
  // A JSON parse failure here almost always means an HTML page came back
  // (SPA fallback / static server) because the API backend isn't reachable.
  const contentType = res.headers.get('content-type') ?? ''
  if (!contentType.includes('application/json')) {
    signalBackendDown()
    throw new Error(
      `${res.status}: expected JSON from ${url(path)} but got '${contentType || 'unknown'}'. ` +
        (backendStartupError ??
          `Is the API backend running on ${BASE || 'the vite proxy target (localhost:8765)'}?`),
    )
  }
  if (!res.ok) throw new Error(`${res.status}: ${text}`)
  return JSON.parse(text) as T
}

/**
 * POST one owner-qualified remote turn (#1203, ADR-0036): the endpoint
 * answers immediately ("run started") and every event arrives on the
 * hub WebSocket under the owner-qualified key (remoteHubKey) - there is
 * no response stream to read any more. The local UI talks to its
 * loopback backend, which resolves owner/lease state and dispatches
 * workspace tools to the host - so no credentials or headers are sent
 * here (mirrors the edit-API contract test above: the browser never
 * holds the host passphrase).
 *
 * Throws on a non-OK response (409 busy / 503 shutdown) - the caller
 * rolls its optimistic rows back. The signal is kept for the caller's
 * own bookkeeping; an abort no longer cancels the run (the run is
 * server-owned - the cancel endpoint is the only stop channel).
 */
export async function postRemoteTurn(
  hostId: string,
  conversationId: string,
  message: string,
  workspace: string,
  signal?: AbortSignal,
): Promise<void> {
  let res: Response
  try {
    res = await fetch(
      url(`/api/remote/devices/${encodeURIComponent(hostId)}/turns/${encodeURIComponent(conversationId)}`),
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message, workspace }),
        signal,
      },
    )
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    signalBackendDown()
    throw e
  }
  if (!res.ok) {
    throw new Error(`Remote turn error ${res.status}: ${await res.text()}`)
  }
}

export const cancelRemoteDeviceTurn = (hostId: string, conversationId: string) =>
  api<{ ok: boolean; cancelled: boolean }>(
    `/api/remote/devices/${encodeURIComponent(hostId)}/turns/${encodeURIComponent(conversationId)}/cancel`,
    { method: 'POST' },
  )

export interface ConversationRow {
  id: number
  title: string
  workspace: string | null
  created_at: string
  updated_at: string
  /** 'agent' = a scheduled agent's pinned chat (issue #41). */
  chat_type?: 'chat' | 'agent'
  /** #51/#76: the chat's pinned scope. model: bare id or "provider::model";
   *  effort: '' = Default (reasoning_effort param not sent). */
  model?: string
  effort?: string
  /** #383: the chat's pinned sub-agent scope; '' = sub-agent: auto. */
  subagent_model?: string
  /** #844 (follow-up): the durable session objective (the root user prompt),
   *  persisted per turn and re-injected into every turn's context. NULL/empty
   *  = no active objective. Surfaced as the top-of-chat objective card. */
  session_goal?: string | null
  /** #855: the durable multi-goal checklist (JSON of TodoItem[]), persisted
   *  by TodoWrite and re-injected into every turn's context. NULL/empty = no
   *  active checklist. Surfaced as the goal card's checklist. */
  session_todos?: string | null
  /** #1217: the conversation's durable fold metadata. NULL = no fold has
   *  committed. The chat-open paths carry these into loadHistory so the
   *  persistent fold marker (a UI-only row, never persisted) is
   *  reconstructed from the fold's durable record after a reload. */
  compaction_watermark?: number | null
  compaction_summary?: string | null
}

export interface ContextInfo {
  /** Exact tokens (usage.prompt_tokens) of the session's latest model call. */
  context_tokens: number | null
  /** Model id the count was measured with (may differ from the active model). */
  context_model: string | null
  /** Currently active model id. */
  model: string | null
  /** Resolved context window (override -> provider -> table), null = unknown. */
  context_window: number | null
  /** Cumulative billed cost for this conversation (issue #627). */
  cost_spent: number | null
  /** Cumulative completion tokens for this conversation (#627). */
  completion_tokens_total: number | null
  /** #1342: the spend dial - tokens spent against the ceiling (null =
   *  no ceiling has ever run: the dial does not exist for this chat). */
  tokens_spent: number | null
  /** #1342: this chat's token ceiling (null = unset). */
  token_ceiling: number | null
  /** #1342: true when any counted call reported no provider usage and
   *  the counter took the calibrated estimate. */
  tokens_estimated: boolean
}

export const getContext = (id: number) =>
  api<ContextInfo>(`/api/conversations/${id}/context`)

/** Everything the status strip's git cluster reads: branch, dirty state,
 *  +N −N line counts, local vs upstream hashes, ahead/behind, file counts. */
export interface GitInfo {
  branch: string
  upstream: string | null
  local_hash: string | null
  remote_hash: string | null
  ahead: number
  behind: number
  added: number
  deleted: number
  dirty: boolean
  untracked: number
  changed: number
  /** #333: present (and every other field absent) when a remote host is
      unreachable — the strip renders the explicit offline chip instead of
      the old silent-by-absence null. */
  offline?: true
}

export const getGitInfo = (id: number) =>
  api<{ info: GitInfo | null }>(`/api/conversations/${id}/git-info`)

export const getGitBranches = (id: number) =>
  api<{ branches: string[] }>(`/api/conversations/${id}/git-branches`)

/** #361: switch the workspace to a branch - a plain checkout of the ONE
 *  tree; git's own refusals arrive as the error. */
export interface BranchSelectResult {
  ok: boolean
  branch?: string
  created?: boolean
  error?: string
}

export const selectConversationBranch = (id: number, branch: string) =>
  api<BranchSelectResult>(`/api/conversations/${id}/branch-select`, {
    method: 'POST',
    body: JSON.stringify({ branch }),
  })

/** Draft card: checkout on an unsaved chat's local destination workspace. */
export const selectWorkspaceBranch = (workspace: string, branch: string) =>
  api<BranchSelectResult>(`/api/workspaces/branch-select?workspace=${encodeURIComponent(workspace)}`, {
    method: 'POST',
    body: JSON.stringify({ branch }),
  })

export const listConversations = () =>
  api<ConversationRow[]>('/api/conversations')

/** #893 (part 2): a short model-produced line for the goal overlay.
 *  Display-only — the backend never lets this touch the verbatim goal.
 *  When `conversationId` is given, the backend rides that row's pinned
 *  model (the model the turn runs on); `providerModel` is an explicit
 *  override that wins. No conversation = the config's active model. */
export const summarizeObjectiveText = (
  text: string,
  providerModel = '',
  conversationId: number | null = null,
) =>
  api<{ summary: string; fallback: boolean }>('/api/summarize/objective', {
    method: 'POST',
    body: JSON.stringify({
      text,
      provider_model: providerModel,
      conversation_id: conversationId,
    }),
  })

/** One conversation row (404s throw; includes model/effort since #51/#76). */
export const getConversation = (id: number) =>
  api<ConversationRow>(`/api/conversations/${id}`)

export const createConversation = (
  title: string,
  workspace?: string | null,
  scope?: { model?: string; effort?: string; subagent_model?: string },
) =>
  api<{ id: number }>('/api/conversations', {
    method: 'POST',
    body: JSON.stringify({
      title,
      // #382: '' is the Default pseudo-workspace and must travel as null —
      // the sidebar groups Default by NULL matching; a stored '' drops the
      // chat from every group (the backend also normalizes, this is belt).
      workspace: workspace || null,
      model: scope?.model ?? '',
      effort: scope?.effort ?? '',
      subagent_model: scope?.subagent_model ?? '',
    }),
  })

export interface StoredMessage {
  id: number
  role: string
  content: string
  /** #226: the spoken briefing that accompanied an assistant emission. */
  say?: string | null
  /** #1386 review: attribution of the `say` line - the backend stores 1/0/None
   *  and reads it as a number; the remote commit wire sends the boolean
   *  (the backend collapses either form to its 1/0/None contract). */
  say_is_fallback?: number | boolean | null
  /** #198: structural tag on the row, e.g. {"agent_prompt": true} for a
   *  scheduled fire's persisted effective prompt (rendered as a chip).
   *  #1333: {"peer_note": {...}} marks a peer-note row (rendered as a
   *  labeled peer-note chip). */
  meta?: { agent_prompt?: boolean;
           /** #1382: the drained fire's slot label ("07:00") - the chip's title. */
           fire_label?: string;
           peer_note?: { sender_conv_id?: number | null;
                         sender_name?: string };
           /** #1334: {"watch_notice": {...}} marks a run-end watch
            *  notice row (rendered as a labeled watch chip). */
           watch_notice?: { target_conv_id?: number | null;
                           target_name?: string; end_state?: string };
           /** #1366: a handoff-brief receipt row carries
            *  {"handoff_brief": {...}} and renders as a labeled chip. */
           handoff_brief?: { conversation_id?: number | null;
                            goal?: string } } | null
  images?: string[] | null
  /** Structured text attachments (#142), parsed from the messages column. */
  attachments?: Array<{ name: string; size: number; content?: string; path?: string }> | null
  tool_call_id?: string | null
  /** #445: server-measured tool-call duration in ms (tool rows only). */
  duration_ms?: number | null
  tool_calls: Array<{
    id?: string
    type?: string
    function?: { name?: string; arguments?: string }
  }> | null
  sub_agent_transcript?: {
    agent_type?: string
    status?: string
    turns?: number
    output?: string
    note?: string
    transcript?: Array<{
      role: string
      content: string
      name?: string
      tool_call_id?: string
      args?: unknown
      /** #445: server-measured duration of this nested call. */
      duration_ms?: number
    }>
  } | null
}

export const getMessages = (id: number) =>
  api<StoredMessage[]>(`/api/conversations/${id}/messages`)

/** #1455: one page of the newest transcript rows. ``before`` is the
 *  scroll-up cursor (the oldest row id currently in the buffer): the
 *  response holds the newest ``limit`` rows strictly older than it,
 *  ascending. Param-less ``getMessages`` stays the full-transcript read
 *  (export, search, remote sync untouched). */
export const getMessagePage = (id: number, limit: number, before?: number | null) => {
  const qs = new URLSearchParams()
  qs.set("limit", String(limit))
  if (before !== null && before !== undefined) qs.set("before_id", String(before))
  return api<StoredMessage[]>(`/api/conversations/${id}/messages?${qs.toString()}`)
}

// ---------------------------------------------------------------- agent board (#1462)

/** One entry on the shared agent board (backend board_entries row). */
export interface BoardEntry {
  id: number
  created_at: string
  author: string
  kind: 'chat' | 'scheduled' | 'user'
  text: string
  workspace: string | null
  conversation_id: number | null
}

/** The newest entries on one workspace's board, oldest-first. */
export const getBoard = (workspace: string, limit = 50, kind?: string) => {
  const q = new URLSearchParams({ workspace: workspace || '', limit: String(limit) })
  if (kind) q.set('kind', kind)
  return api<{ entries: BoardEntry[]; count: number }>(`/api/board?${q}`)
}

/** Post one owner entry (kind 'user') on the board. */
export const postBoard = (workspace: string, text: string) =>
  api<{ posted: BoardEntry; id: number }>('/api/board', {
    method: 'POST',
    body: JSON.stringify({ text, workspace: workspace || null }),
  })

/** The ticker's poll surface: total count + newest entry + unread delta. */
export const getBoardCount = (workspace: string, since = 0) => {
  const q = new URLSearchParams({ workspace: workspace || '', since: String(since) })
  return api<{ count: number; new_count: number; latest: BoardEntry | null }>(
    `/api/board/count?${q}`,
  )
}

/** URL for a stored image (rel path under the backend's image store:
 * backend/data/images in dev, ~/.yaah/images in packaged builds). */
export const imageUrl = (rel: string) =>
  `${BASE}/api/images/${rel}${lanTokenQuery()}`

/** Owner-scoped media URL for a cached transcript owned by a remote device. */
/** LAN-token-aware URL for a remote device's cached image (rel may carry
 *  colons — see remoteMediaRef). The lightbox save path uses this to fetch
 *  the raw bytes for remote-device images. */
export const remoteDeviceImageUrl = (hostId: string, rel: string) =>
  `${BASE}/api/remote/devices/${encodeURIComponent(hostId)}/images/${rel.split('/').map(encodeURIComponent).join('/')}${lanTokenQuery()}`

/** Internal transcript-viewer reference that keeps media tied to its owner. */
export const remoteMediaRef = (hostId: string, rel: string) => `remote-image:${hostId}:${rel}`

// ---------------------------------------------------------------- config

export interface ProviderConfig {
  api_base: string
  api_key: string // masked from server: 'set' or ''
  model: string
  /** Freeze each conversation's prompt head (local prefix-caching providers). */
  static_system_prompt?: boolean
  /** #1247: per-provider TLS opt-in — skip certificate verification for
   *  this provider's https endpoint (self-signed LAN certs). */
  allow_self_signed?: boolean
  /** #1256: the endpoint the waiver was approved for. When this differs
   *  from api_base the effective grant is off until re-approval. */
  self_signed_api_base?: string
}

export interface AgentConfig {
  providers: Record<string, ProviderConfig>
  active_provider: string
  api_base: string // derived from active provider
  api_key: string // masked, derived
  model: string // derived
  max_steps?: number
  /** Reasoning effort (#6): "" = don't send the param; low | medium | high. */
  reasoning_effort?: string
  /** Workspace used last, restored into the sidebar on startup. */
  last_workspace?: string
  /** Access mode gating tool execution: ask | plan | full. */
  access_mode?: 'ask' | 'plan' | 'full'
  /** Sub-agent routing (#383): a provider name or complete
   *  "provider::model"; "" = inherit the parent conversation's model.
   *  Bare values (older configs) qualify at resolve time. */
  subagent_provider?: string
  /** Interface scale (CSS zoom on the app root); 1.0 = default ramp. */
  ui_scale?: number
  /** Per-model context-window overrides (model id -> tokens). Legacy
   *  flat form; superseded by `model_context` but still honored. */
  context_window_overrides?: Record<string, number>
  /** Per-model context windows (model id -> { context_window }). */
  model_context?: Record<string, { context_window: number }>
  /** Image generation (sd-server): own Settings block; api_base doubles
   *  as the configured flag for the generate_image tool. */
  image_generation?: { provider: string; api_base: string; size: string }
  /** Per-model step budgets (issue #111; model id -> steps, 0 = unlimited). */
  model_steps?: Record<string, number>
  /** Voice dictation; cloud_api_key arrives masked ("set" | ""). */
  voice?: {
    engine: 'local' | 'cloud'
    cloud_endpoint: string
    cloud_api_key: string
    cloud_model: string
    /** System-wide push-to-talk hotkey (Tauri accelerator, "" disables). */
    ptt_hotkey: string
    /** Read-aloud (TTS): on/off, voice name, speaking rate. */
    tts_enabled?: boolean
    tts_voice?: string
    tts_speed?: number
    /** #207: spoken-briefing (<say>) generation on/off (default on). */
    say_emissions?: boolean
    /** #207: show captured briefings on their messages in chat. */
    say_in_chat?: boolean
    /** #295: narrator persona for spoken briefings; unknown/unset reads
     *  neutral server-side. Fixed v1 enum neutral | jester | elitest. */
    say_persona?: string
    /** Narration engine (#205): local Kokoro or a remote
     *  OpenAI-compatible /v1/audio/speech endpoint. */
    tts_engine?: 'local' | 'remote'
    tts_endpoint?: string
    /** Arrives masked ("set" | ""); a fresh value replaces the stored key. */
    tts_api_key?: string
    tts_model?: string
    /** #443: remote dialect when tts_engine is remote. */
    tts_remote_api?: 'openai' | 'moss'
    /** #443: MOSS language hint. */
    tts_moss_lang?: string
    /** #443: MOSS reference-clip name; "" = reference-less. */
    tts_moss_ref?: string
    /** Notification chimes (#29): run-finished + question-pending sounds. */
    sounds_enabled?: boolean
  }
  /** LAN hosting (this instance as a host). */
  remote?: {
    hosting_enabled: boolean
    passphrase: string
    display_name: string
  }
  /** Windows Sandbox block (#112); Settings toggles only `enabled`. */
  sandbox?: {
    enabled: boolean
    toolkit_dir?: string
    networking?: string
    memory_mb?: number
    vgpu?: string
    map_workspace?: boolean
    startup_timeout?: number
    auto_reboot_on_crash?: boolean
  }
  /** Persistent-memory block (#169); Settings toggles only `enabled`.
   *  Default OFF (opt-in): no memory tools, no prompt block. */
  memory?: {
    enabled: boolean
  }
  /** Windows-MCP integration block (#961); Settings toggles only `enabled`.
   *  Master switch for the MCP surface (sandbox GUI layer + host-side
   *  control). Default ON; a power switch, not a server-registration form.
   *  `host.enabled` (#959, default OFF) gates the host-desktop surface. */
  mcp?: {
    enabled: boolean
    host?: {
      enabled: boolean
    }
  }
}

export const getConfig = () => api<AgentConfig>('/api/config')

/** Probe an sd-server's OpenAI-compatible /v1/models (Settings Test button). */
/** LoRA catalog for the configured image provider (#398): classifications
 *  from the last scan + a notice when files need the /loras command. */
export const getLoraCatalog = () =>
  api<{
    loras: Array<{
      path: string
      name: string
      class: string
      trigger: string | null
      multiplier: number | null
      warning?: string
    }>
    count: number
    unknown_count: number
    scanned_at: string | null
    notice: string | null
  }>('/api/loras')

export const probeImageProvider = (apiBase: string) =>
  api<{ ok: boolean; models?: string[]; error?: string }>('/api/image-provider/probe', {
    method: 'POST',
    body: JSON.stringify({ api_base: apiBase }),
  })

/** Remember the workspace for the next app launch (stored in config.json). */
export const updateLastWorkspace = (workspace: string) =>
  api<{ ok: boolean }>('/api/config/last-workspace', {
    method: 'POST',
    body: JSON.stringify({ workspace }),
  })
export const updateConfig = (
  patch: Partial<{
    providers: Record<string, Partial<ProviderConfig>>
    active_provider: string
    max_steps: number
    reasoning_effort: string
    ui_scale: number
    access_mode: 'ask' | 'plan' | 'full'
    /** Sub-agent routing override (#383): provider name or
     *  "provider::model"; "" = inherit parent model. */
    subagent_provider?: string
    /** Image generation block (sd-server): merged server-side, so a
     *  partial save never wipes sibling keys. */
    image_generation?: { provider?: string; api_base?: string; size?: string }
    context_window_overrides: Record<string, number | null>
    /** Per-model context windows: the authoritative map when present. */
    model_context?: Record<string, { context_window: number | null }>
    /** Per-model step budgets: authoritative map when present (#111). */
    model_steps?: Record<string, number>
    voice?: Partial<AgentConfig['voice']>
    remote?: Partial<AgentConfig['remote']>
    /** #988: LAN thin-client hosting. The dedicated pairing passphrase is
     *  write-only ("" = clear, "set" echoes are ignored server-side);
     *  sessions are owned by the /api/lan/sessions routes. */
    lan_hosting?: { enabled?: boolean; port?: number; pair_passphrase?: string }
    sandbox?: Partial<AgentConfig['sandbox']>
    memory?: Partial<AgentConfig['memory']>
    /** #961/#959: the master switch and the host-control sub-flag are
     *  shallow-merged server-side, so a host-only save never wipes the
     *  master (and vice versa). */
    mcp?: { enabled?: boolean; host?: { enabled?: boolean } }
  }>,
) =>
  api<{ ok: boolean }>('/api/config', {
    method: 'PUT',
    body: JSON.stringify(patch),
  })

/** Pick a model from a provider's group: activates that provider. */
export const setActiveModel = (provider: string, model: string) =>
  api<{ ok: boolean }>('/api/config/active-model', {
    method: 'POST',
    body: JSON.stringify({ provider, model }),
  })

export interface ProviderPreset {
  api_base: string
  model: string
  needs_api_key: boolean
  supports_tools: boolean | null
}

export const getProviders = () =>
  api<Record<string, ProviderPreset>>('/api/providers')

/** Windows Sandbox feature/config state for the Settings toggle (#112).
 *  When the Windows feature is missing, `enable_command` and `bios_hint`
 *  carry the guidance the UI renders instead of a working toggle. */
export interface SandboxStatus {
  available: boolean
  enabled: boolean
  running: boolean
  toolkit_host?: string
  enable_command?: string
  bios_hint?: string
}
export const getSandboxStatus = () => api<SandboxStatus>('/api/sandbox/status')

// ---- Detached processes (issue #770, stage 2) ----

/** One detached process this backend started. The registry is advisory: a
 *  child outlives the backend by design, so after a restart this list is
 *  empty while real processes still run. */
export interface DetachedProcess {
  pid: number
  command: string
  cwd: string
  log_path: string
  started: number
  conversation_id: number | null
  alive: boolean
}

export interface DetachedProcessList {
  processes: DetachedProcess[]
  /** How many rows the backend can vouch for -- never a claim about every
   *  process on the machine. */
  known: number
}

export const listProcesses = () =>
  api<DetachedProcessList>('/api/processes')

/** Stop one detached process (whole tree). Refused (400) for any PID the
 *  backend did not record as agent-spawned. */
export const stopProcess = (pid: number) =>
  api<{ stopped: boolean; pid: number; killed: boolean; command?: string }>(
    '/api/processes/stop',
    { method: 'POST', body: JSON.stringify({ pid }) },
  )

// ---- Interceptor browser control (issue #635, spec #630) ----

/** One skill slot's link state, from the manager's status contract (t1). */
export type InterceptorLinkState = 'linked' | 'not linked'

/** The manager's status contract (backend/agent/interceptor.py status()),
 *  plus `pinned`: the committed installer manifest the API route attaches.
 *  Shapes the three chip states via installed + extension:
 *  not installed / installed-extension missing / ready. */
export interface InterceptorStatus {
  installed: 'installed' | 'not installed'
  version: string | null
  skill_links: Record<string, InterceptorLinkState>
  /** 'x/total' over the three skill slots. */
  skill_links_summary: string
  extension: 'ready' | 'extension missing'
  /** The unpacked-extension folder Chrome must load (t6-guided-panel),
   *  attached by the status routes -- null/absent when there is no
   *  folder to point at (never a wrong path). */
  extension_path?: string | null
  cli: string | null
  pinned: {
    name?: string
    version?: string
    url?: string
    sha256?: string
    license?: string
    notes?: string
  } | null
}

/** The install route's nested status: interceptor.status() verbatim —
 *  WITHOUT `pinned` (only the GET route attaches the manifest), but WITH
 *  `extension_path`: the guided panel needs the real folder right after
 *  install, not at the next mount. */
export type InterceptorInstallStatus = Omit<InterceptorStatus, 'pinned'>

/** Install flow result (t2): the manager's outcome keys plus the
 *  post-install status under `status` — one shape the UI renders
 *  directly. did_install distinguishes a first install from the
 *  idempotent re-click (safe to press twice). */
export interface InterceptorInstallResult {
  installed: boolean
  did_install: boolean
  junctions: Record<string, string>
  marker: boolean
  note?: string
  status: InterceptorInstallStatus
}

/** Links DELETE result: what was removed and what was left in place, so
 *  the UI can surface exactly why a slot survived. */
export interface InterceptorLinksResult {
  removed: string[]
  skipped: Record<string, string>
}

export const getInterceptorStatus = () => api<InterceptorStatus>('/api/interceptor/status')

export const installInterceptor = () =>
  api<InterceptorInstallResult>('/api/interceptor/install', { method: 'POST' })

export const deleteInterceptorLinks = () =>
  api<InterceptorLinksResult>('/api/interceptor/links', { method: 'DELETE' })

/** Per-provider model listing, with the error when a provider is unreachable. */export interface ProviderModelInfo {
  id: string
  reasoning_efforts: string[]
  supports_reasoning: boolean
  /** #1027 (ADR 0029): effort levels the server itself confirmed via
   *  llama.cpp GET /props chat-template caps. Null/absent = the server
   *  advertises nothing (unknown, never "unsupported"). */
  detected_effort_levels?: string[] | null
}

export interface ProviderModels {
  models: string[]
  /** Capability metadata may be absent from OpenAI-compatible catalogs. */
  model_info?: ProviderModelInfo[]
  error?: string
}

/**
 * Models offered by every configured provider, queried in parallel
 * server-side. API keys never leave the backend.
 */
export const listAvailableModels = () =>
  api<{
    providers: Record<string, ProviderModels>
    active_provider: string
    model: string
  }>('/api/models/available')

/** Resolved context window for one model: Settings override (per-model
 *  context) -> provider report -> built-in table -> null. Used by Settings
 *  to pre-fill the context-window field with the model's known default. */
export const getResolvedContextWindow = (model: string) =>
  api<{ model: string; context_window: number | null }>(
    `/api/context-window?model=${encodeURIComponent(model)}`,
  )

// ---------------------------------------------------------------- files

export interface FileEntry {
  name: string
  path: string
  type: 'file' | 'dir'
  children?: FileEntry[]
  /** True when children were not loaded yet (fetch via getFileChildren). */
  lazy?: boolean
}

export const getFileTree = (workspace: string) =>
  api<{ root: string; tree: FileEntry[] }>(
    `/api/files?workspace=${encodeURIComponent(workspace)}`,
  )

/** Children of one directory (lazy tree expansion; dirs come back lazy). */
export const getFileChildren = (workspace: string, path: string) =>
  api<{ entries: FileEntry[] }>(
    `/api/files/children?workspace=${encodeURIComponent(workspace)}&path=${encodeURIComponent(path)}`,
  )

/**
 * Containment-checked existence probe for chat path linkification (#258).
 * The backend answers `{ exists: bool }` — False for missing files AND for
 * anything escaping the workspace, so a probe never becomes an oracle.
 */
export const checkFileExists = (workspace: string, path: string) =>
  api<{ exists: boolean }>(
    `/api/files/exists?workspace=${encodeURIComponent(workspace)}&path=${encodeURIComponent(path)}`,
  ).then((r) => r.exists)

export const previewFile = (
  workspace: string,
  path: string,
  startLine?: number,
  endLine?: number,
) =>
  api<{
    path: string
    total_lines: number
    start_line: number
    end_line: number
    content: string
    truncated: boolean
  }>('/api/files/preview', {
    method: 'POST',
    body: JSON.stringify({
      workspace,
      path,
      start_line: startLine ?? null,
      end_line: endLine ?? null,
    }),
  })

export const updateConversation = (
  id: number,
  fields: {
    title?: string
    workspace?: string | null
    system_prompt_override?: string | null
    /** #51/#76: the chat's pinned scope; '' = Default (param not sent). */
    model?: string
    effort?: string
    /** #383: the chat's pinned sub-agent scope; '' = sub-agent: auto. */
    subagent_model?: string
  },
) =>
  api<{ ok: boolean }>(`/api/conversations/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(fields),
  })

export const deleteConversation = (id: number) =>
  api<{ ok: boolean }>(`/api/conversations/${id}`, { method: 'DELETE' })

/** Move a chat to another workspace (issue #8). Backend re-files the row
 *  (null = the Default pseudo-workspace) AND the turn endpoint derives each
 *  turn's working directory from that row — so the chat's messages now run
 *  inside the target workspace, not merely sit under its sidebar group.
 *  The backend refuses with 409 while a run is active / messages queued. */
export const moveConversation = (id: number, workspace: string | null) =>
  api<{ ok: boolean; workspace: string | null; target_id: number | null }>(
    `/api/conversations/${id}/move`,
    {
      method: 'POST',
      // #382: '' (Default) must travel as null — see createConversation.
      body: JSON.stringify({ workspace: workspace || null }),
    },
  )

// ---------------------------------------------------------------- workspaces

export interface WorkspaceRow {
  id: number
  /** null = the Default pseudo-workspace (no root directory). */
  path: string | null
  label: string
  last_opened_at: string | null
  exists: boolean
  conversation_count: number
  /** #42: manual sidebar position; null = never manually ordered. */
  position?: number | null
  owner_id?: string | null
  device_status?: 'local' | 'online' | 'offline' | 'cached' | 'error'
}

export const listWorkspaces = () => api<WorkspaceRow[]>('/api/workspaces')

/** Draft card: current branch + local branch names for an unsaved chat's
 *  destination workspace (backend: /api/workspaces/git-branches). */
export interface WorkspaceBranches {
  branch: string | null
  branches: string[]
  offline?: boolean
  error?: string
}

export const getWorkspaceBranches = (workspace: string) =>
  api<WorkspaceBranches>(`/api/workspaces/git-branches?workspace=${encodeURIComponent(workspace)}`)

/** This machine's registry only. */
export const listLocalWorkspaces = () =>
  api<WorkspaceRow[]>('/api/workspaces/local')

export const addWorkspace = (path: string, ownerId?: string) =>
  api<WorkspaceRow>('/api/workspaces', {
    method: 'POST',
    body: JSON.stringify({ path, owner_id: ownerId }),
  })

/** #42: persist the sidebar's manual workspace order (local rows only). */
export const reorderWorkspaces = (orderedIds: number[]) =>
  api<{ ok: boolean }>('/api/workspaces/reorder', {
    method: 'POST',
    body: JSON.stringify({ ordered_ids: orderedIds }),
  })

// #361: the direct world - the workspace's branch is switched by a plain
// checkout (the chip's dropdown or an agent's branch_select); drafts carry
// no branch pick anymore.

export const deleteWorkspace = (id: number, ownerId?: string) =>
  api<{ ok: boolean; relocated: number }>(
    `/api/workspaces/${id}${ownerId ? `?owner_id=${encodeURIComponent(ownerId)}` : ''}`,
    { method: 'DELETE' },
  )

/** #1472: set a workspace's custom display label (empty/null resets to basename). */
export const setWorkspaceLabel = (id: number, label: string | null) =>
  api<{ ok: boolean; id: number; label: string }>(
    `/api/workspaces/${id}`,
    {
      method: 'PATCH',
      body: JSON.stringify({ label }),
    },
  )

// The export endpoint sets Content-Disposition: attachment, but the `download`
// attribute on an anchor is ignored cross-origin (tauri.localhost -> 127.0.0.1),
// so we fetch the body ourselves and trigger the download from a blob URL.
export async function exportConversationMarkdown(id: number, title: string) {
  const res = await fetch(url(`/api/conversations/${id}/export`))
  if (!res.ok) throw new Error(`${res.status}: export failed`)
  const blob = await res.blob()
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = `${title.replace(/[^\w -]/g, '').trim() || 'conversation'}.md`
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(a.href)
}

// Lightbox save: same cross-origin story as the export above - the `download`
// attribute is ignored on tauri.localhost -> 127.0.0.1 image URLs, so the body
// is fetched and re-saved from a blob. `src` is an imageSrc() value: a data
// URL (optimistic attachments) or a backend image URL (stored rel paths).
export async function saveImageFromUrl(src: string, fallbackName: string) {
  const res = await fetch(src)
  if (!res.ok) throw new Error(`${res.status}: image save failed`)
  const blob = await res.blob()
  const name = fallbackName.split('/').pop()?.replace(/[\\/:*?"<>|]/g, '_') || 'image.png'
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(a.href)
}

/** Re-encode any image blob as PNG for the clipboard write: Chromium-based
 *  webviews reject image types other than PNG on write ("not supported on
 *  write"), so a JPEG attachment would fail to copy. createImageBitmap on the
 *  fetched blob (not an <img> src) keeps the canvas untainted even for
 *  cross-origin URLs. CodeRabbit #1277 round. */
async function toPngBlob(blob: Blob): Promise<Blob> {
  const bmp = await createImageBitmap(blob)
  const canvas = document.createElement('canvas')
  canvas.width = bmp.width
  canvas.height = bmp.height
  canvas.getContext('2d')?.drawImage(bmp, 0, 0)
  bmp.close?.()
  const out = await new Promise<Blob | null>((resolve) =>
    canvas.toBlob(resolve, 'image/png'),
  )
  if (!out) throw new Error('png conversion failed')
  return out
}

/**
 * Lightbox copy: put the image on the clipboard so it can be pasted into
 * chat, mail, or an editor. Data URLs decode straight from base64; URL refs
 * go through the same fetch the save uses, so the LAN token rides along.
 * Only PNG is written: anything else is re-encoded first, and the write is
 * keyed image/png. `isLatest` (when given) is re-checked right before the
 * write: a copy superseded by a newer one must not land on the clipboard
 * afterwards - the caller's generation guard only covers the notice.
 */
export async function copyImageFromUrl(src: string, isLatest?: () => boolean) {
  let blob: Blob
  if (src.startsWith('data:')) {
    const comma = src.indexOf(',')
    const meta = src.slice(5, comma)
    const mime = meta.split(';')[0] || 'image/png'
    const bytes = Uint8Array.from(atob(src.slice(comma + 1)), (c) => c.charCodeAt(0))
    blob = new Blob([bytes], { type: mime })
  } else {
    const res = await fetch(src)
    if (!res.ok) throw new Error(`${res.status}: image copy failed`)
    blob = await res.blob()
  }
  if (isLatest && !isLatest()) {
    throw new Error('copy superseded by a newer copy')
  }
  if (blob.type !== 'image/png') blob = await toPngBlob(blob)
  if (typeof ClipboardItem === 'undefined') {
    throw new Error('this webview has no clipboard image support')
  }
  if (isLatest && !isLatest()) {
    throw new Error('copy superseded by a newer copy')
  }
  await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
}

export const cancelAgent = (id: number) =>
  api<{ ok: boolean }>(`/api/agent/${id}/cancel`, { method: 'POST' })

// ---- Message queue + steering (issue #7) ----

export interface QueuedItem {
  id: number
  text: string
  skills: string[]
  images: string[]
}

export const queueMessage = (
  id: number,
  message: string,
  skills: string[] = [],
  images: string[] = [],
  /** Structured text attachments (#142). */
  attachments: Array<Record<string, unknown>> = [],
) =>
  api<{ ok: boolean; item: QueuedItem }>(`/api/agent/${id}/queue`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, skills, images, attachments }),
  })

export const steerAgent = (id: number) =>
  api<{ ok: boolean; run_ended?: boolean; queued?: Array<{ id: number; text: string; skills?: string[]; images?: string[] }> }>(`/api/agent/${id}/steer`, { method: 'POST' })

/** Answer a pending ask_user question; the blocked agent loop resumes. */
export const submitAnswer = (id: number, callId: string, answer: string) =>
  api<{ ok: boolean }>(`/api/conversations/${id}/answer`, {
    method: 'POST',
    body: JSON.stringify({ call_id: callId, answer }),
  })

/** Answer a pending ask_user question in a remote-device turn (#308 follow-up). */
export const submitRemoteAnswer = (hostId: string, conversationId: string, callId: string, answer: string) =>
  api<{ ok: boolean }>(`/api/remote/devices/${encodeURIComponent(hostId)}/turns/${encodeURIComponent(conversationId)}/answer`, {
    method: 'POST',
    body: JSON.stringify({ call_id: callId, answer }),
  })

// ---------------------------------------------------------------- skills

export interface SkillInfo {
  name: string
  description: string
  disable_model_invocation: boolean
  path: string
}

export const listSkills = () => api<{ skills: SkillInfo[] }>('/api/skills')

export const refreshSkills = () =>
  api<{ skills: SkillInfo[] }>('/api/skills/refresh', { method: 'POST' })

// ---- Scheduled agents (issue #41) ----

export type AgentScheduleType = 'interval' | 'daily' | 'weekly'
export interface AgentScheduleSpec {
  minutes?: number
  time?: string
  weekday?: number
}

export interface AgentInstruction {
  id: number
  agent_id: string
  content: string
  created_at: string
}

export interface ScheduledAgent {
  id: string
  workspace: string
  name: string
  prompt: string
  schedule_type: AgentScheduleType
  schedule_spec: AgentScheduleSpec
  schedule_text: string
  model: string
  effort: string
  /** #383: the agent's pinned sub-agent scope; '' = sub-agent: auto. */
  subagent_model: string
  notify_on_success: boolean
  enabled: boolean
  /** #1342: the spend dial's token ceiling for every fire of this
   *  schedule; 0 = unset (fires run byte-identically). */
  token_ceiling: number
  conversation_id: number
  next_fire_at: string
  last_fired_at: string
  last_finished_at: string
  last_status: string
  running: boolean
  /** #1382: pending fire-queue rows for this agent (sidebar marker). */
  pending_fires: number
  instructions: AgentInstruction[]
  /** #1359: the agent's sentinel watch rows (render-time count + editor). */
  sentinels: AgentSentinel[]
  chat_title: string
}

/** #1359: one sentinel row - a zero-token watch script. The tick runs only
 *  the script; a non-zero exit wakes the target agent with the output. */
export interface AgentSentinel {
  id: string
  agent_id: string
  name: string
  schedule_type: AgentScheduleType
  schedule_spec: AgentScheduleSpec
  schedule_text: string
  script: string
  timeout_seconds: number
  /** armed | paused. */
  state: string
  enabled: boolean
  /** Dampening: an identical consecutive payload suppresses the wake. */
  dampening: boolean
  last_run_at: string | null
  /** silent | signal | error | ''. */
  last_state: string
  /** Truncated stdout of the last tick (the editor's "last ran" surface). */
  last_output: string
  error_count: number
  suppressed_count: number
  next_fire_at: string | null
}

/** The sentinel editor payload (create + replace share one shape). */
export interface AgentSentinelBody {
  name: string
  schedule_type: AgentScheduleType
  schedule_spec: AgentScheduleSpec
  script: string
  timeout_seconds: number
  state: 'armed' | 'paused'
  dampening: boolean
}

export interface AgentsPayload {
  agents: ScheduledAgent[]
  retry: { retry_count: number; retry_backoff_minutes: number }
}

/** The edit/create form payload — the dialogue edits the whole record.
 *  #1139: approval_policy / say_mode / memory_enabled / allow_ask_user /
 *  retention are retired from the payload — the API rejects them (400). */
export type AgentBody = Omit<
  ScheduledAgent,
  'id' | 'schedule_spec' | 'schedule_text' | 'running' | 'instructions' | 'chat_title' |
    'conversation_id' | 'next_fire_at' | 'last_fired_at' | 'last_finished_at' | 'last_status' |
    'pending_fires' | 'sentinels'
> & { schedule_spec: AgentScheduleSpec }

export const listAgents = () => api<AgentsPayload>('/api/agents')

/** One live UI-stream event of a scheduled agent run (see getAgentTape). */
/** #1182 review round 14: the tape snapshot's pending ask_user
 *  hydration payload - the registration data of the question the run is
 *  currently waiting on (call_id + args), never the answer. A client
 *  that subscribes mid-run seeds its cursor past the question's
 *  tool_start; this is how its card gets restored. */
export interface AgentTapePendingQuestion {
  call_id: string
  args: {
    question?: string
    options?: Array<{ label: string; description?: string }>
    [k: string]: unknown
  }
  /** #1229 review round 6: the tape sequence of the ask frame that
   *  registered this question - a recovery read landing later must
   *  never regress the card to an OLDER question. */
  tape_seq?: number
}

/** #1229 review round 16: the run's pending APPROVAL or PLAN gate
 *  registration (kind 'approval' or 'plan') - the recovery lane's
 *  hydration source, mirroring pending_question. */
export interface AgentTapeGate {
  call_id: string
  kind?: 'approval' | 'plan'
  tool?: string
  args?: Record<string, unknown>
  tape_seq?: number
}

export interface AgentTapeEvent {
  type: string
  call_id?: string
  args?: unknown
  text?: string
  name?: string
  command?: string
  chunk?: string
  result?: string
  message?: string
  /** #1182 round 14: the tape carries the sequence the backend assigned
   *  to this event - the mirror's drain records it into the delivered-
   *  sequence dedup state, so a late socket frame for the same event
   *  cannot append it a second time. */
  tape_seq?: number
  /** #1182 round 14: tool_result's duration (the chip's elapsed readout). */
  duration_ms?: number
}

/** Poll the in-backend event buffer of the agent run in this conversation:
 * pass back `offset` from the previous call to get only new events.
 *
 * #1101 round 2: `shownMode` is the access mode THIS client's indicator
 * currently shows. While the backend holds a pending mode change (a save
 * from another client), the tool gate waits until every connected client
 * has polled with the new mode - this poll is that acknowledgment. The
 * response's `pendingMode` names the in-flight change when one exists. */
/** Keep the access-mode handshake independent of live event delivery. */
export const syncAgentMode = (id: number, mode: 'ask' | 'plan' | 'full') =>
  api<{ pendingMode?: 'ask' | 'plan' | 'full' }>(
    `/api/agents/tape?conversation_id=${id}&mode_only=true&access_mode=${mode}`,
  )

export const getAgentTape = (
  conversationId: number,
  after: number,
  shownMode?: 'ask' | 'plan' | 'full',
) =>
  api<{
    running: boolean
    offset: number
    events: AgentTapeEvent[]
    /** Latest terminal event of this run, independent of the resume cursor. */
    outcome?: AgentTapeEvent | null
    persisted_text?: { row_id: number; seq: number } | null
    pendingMode?: 'ask' | 'plan' | 'full'
    /** #1182 round 14: the run's pending ask_user registration, when one
     *  is waiting - the mid-run subscriber's hydration source. */
    pending_question?: AgentTapePendingQuestion | null
    /** #1229 review round 16: the run's pending approval/plan gate
     *  registration - the recovery lane hydrates the card from it. */
    pending_gate?: AgentTapeGate | null
    /** #1229 review round 6: the drained queued_autosend items held in
     *  server-side custody - a client that missed the live handoff frame
     *  recovers the prompts here (cleared on acceptance). */
    handoff_items?: Array<{ id: number; text: string; skills?: string[]; images?: string[] }> | null
    /** #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs scoped
     *  to a backend instance"): the backend instance's epoch. The tape
     *  sequences are process-memory, so a restart starts them at 0 - a
     *  client whose cursors came from a DIFFERENT epoch resets both
     *  (the snapshot is the reset signal on the REST side). */
    epoch?: string
  }>(
    `/api/agents/tape?conversation_id=${conversationId}&after=${after}` +
      (shownMode ? `&access_mode=${shownMode}` : ''),
  )

export const addAgent = (body: AgentBody) =>
  api<ScheduledAgent>('/api/agents', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })

export const updateAgent = (id: string, body: AgentBody) =>
  api<ScheduledAgent>(`/api/agents/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })

/** #51/#76: the header selectors of an agent-pinned chat write through to
 *  the owning agent (targeted field patch — no schedule-clock reset). #383:
 *  the sub-agent picker rides the same endpoint. */
/** #1359: sentinel CRUD - the editor's watch-script rows ride their own
 *  routes; the trust pin is the save itself (the owner approved the exact
 *  script text in the form). */
export const addSentinel = (agentId: string, body: AgentSentinelBody) =>
  api<AgentSentinel>(`/api/agents/${encodeURIComponent(agentId)}/sentinels`, {
    method: 'POST',
    body: JSON.stringify(body),
  })

export const updateSentinel = (
  agentId: string,
  sentinelId: string,
  body: AgentSentinelBody,
) =>
  api<AgentSentinel>(
    `/api/agents/${encodeURIComponent(agentId)}/sentinels/${encodeURIComponent(sentinelId)}`,
    { method: 'PATCH', body: JSON.stringify(body) },
  )

export const deleteSentinel = (agentId: string, sentinelId: string) =>
  api<{ ok: boolean }>(
    `/api/agents/${encodeURIComponent(agentId)}/sentinels/${encodeURIComponent(sentinelId)}`,
    { method: 'DELETE' },
  )

export const updateAgentModelEffort = (
  id: string,
  model: string,
  effort: string,
  subagentModel = '',
) =>
  api<ScheduledAgent>(`/api/agents/${encodeURIComponent(id)}/model-effort`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model, effort, subagent_model: subagentModel }),
  })

export const deleteAgent = (id: string) =>
  api<{ ok: boolean }>(`/api/agents/${encodeURIComponent(id)}`, { method: 'DELETE' })

// #1376: a mid-turn collision answered 202 with {ok, busy}. #1382:
// busy is no longer a refusal -- the run is QUEUED (202 {ok, queued});
// the caller decides how to surface it (an info notice, not an error).
export const runAgentNow = (
  id: string,
  opts?: { oneShot?: boolean },
) =>
  api<{ ok: boolean; busy?: boolean; queued?: boolean; detail?: string }>(
    `/api/agents/${encodeURIComponent(id)}/run${opts?.oneShot ? '?one_shot=true' : ''}`,
    { method: 'POST' },
  )

// Standing instructions: typed messages in an agent chat become these; they
// never trigger a run — they ride along with the prompt at every fire.
export const addAgentInstruction = (agentId: string, content: string) =>
  api<AgentInstruction>(`/api/agents/${encodeURIComponent(agentId)}/instructions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
  })

export const updateAgentInstruction = (agentId: string, instructionId: number, content: string) =>
  api<{ ok: boolean }>(
    `/api/agents/${encodeURIComponent(agentId)}/instructions/${instructionId}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
    },
  )

export const deleteAgentInstruction = (agentId: string, instructionId: number) =>
  api<{ ok: boolean }>(
    `/api/agents/${encodeURIComponent(agentId)}/instructions/${instructionId}`,
    { method: 'DELETE' },
  )

export const setAgentRetry = (retry_count: number, retry_backoff_minutes: number) =>
  api<{ ok: boolean }>('/api/agents/retry', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ retry_count, retry_backoff_minutes }),
  })

/** Stage an attached text file inside the workspace; returns the
 *  workspace-relative path the agent's read_file tool can open. */
export const uploadAttachment = (workspace: string, name: string, content: string) =>
  api<{ path: string }>('/api/attachments', {
    method: 'POST',
    body: JSON.stringify({ workspace, name, content }),
  })

export interface TranscribeStatus {
  engine: 'local' | 'cloud'
  local_available: boolean
  local_model: string | null
  cloud_configured: boolean
}

export const transcribeStatus = () => api<TranscribeStatus>('/api/transcribe/status')

/** Transcribe a WAV blob (raw body — keeps the sidecar multipart-free).
 *  `language` is the whisper-detected source language (null when the engine
 *  doesn't report one) — the PTT answer router uses it to reject answers
 *  dictated in a language the option labels aren't written in. */
/** Search across all conversations in all workspaces (#676).
 *  Returns classified results grouped by conversation. */
export async function searchConversations(
  query: string,
  max_results: number = 10,
  signal?: AbortSignal,
): Promise<{ count: number; matches: SearchMatch[]; truncated: boolean }> {
  return api(`/api/search?query=${encodeURIComponent(query)}&max_results=${max_results}`, { signal })
}

export interface SearchMatch {
  kind: 'chat' | 'tool' | 'sub-agent'
  conversation_id: number
  conversation_title: string
  message_id: number
  excerpt: string
  score: number
  workspace?: string
}

export async function transcribeAudio(wav: Blob): Promise<{ text: string; language: string | null }> {
  let res: Response
  try {
    res = await fetch(url('/api/transcribe'), {
      method: 'POST',
      headers: { 'Content-Type': 'audio/wav' },
      body: wav,
    })
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    signalBackendDown()
    throw new Error('Backend is unreachable (restarting)')
  }
  const body = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(body.detail || `transcription failed (${res.status})`)
  return { text: body.text ?? '', language: body.language ?? null }
}

// ---------------------------------------------------------------- tts (read-aloud)

export interface TtsStatus {
  /** Active narration engine (#205): 'local' | 'remote'. */
  engine: 'local' | 'remote'
  /** Active remote dialect (#443): openai or moss (local reads openai). */
  remote_api?: 'openai' | 'moss'
  /** #451: the active voice is Kokoro-family - gates the ear-shaping in
   *  src/speech.ts (mirrors speak.kokoro_voice on the backend). */
  kokoro: boolean
  /** Whether the ACTIVE engine can speak right now (remote = endpoint
   *  configured; local = model present). */
  available: boolean
  /** Local model presence, whatever the engine (drives the download UI). */
  model_available: boolean
  model: string
  model_bytes: number
  voices: string[]
  default_voice: string
  tts_enabled: boolean
  tts_voice: string
  tts_speed: number
  downloading: boolean
}
export const ttsStatus = () => api<TtsStatus>('/api/tts/status')

/** Synthesize a one-line sample through the given engine (#205): the
 *  Settings Test button. `engine` defaults to the saved choice server-side;
 *  the UI passes its on-screen draft so Test reflects unsaved edits.
 *  `model` (optional) is the on-screen remote model draft (#449).
 *  Rejects with the backend's detail — a remote engine surfaces the
 *  server's own error message here (and `.status` drives result styling). */
export async function ttsTest(
  voice: string,
  speed: number,
  engine?: 'local' | 'remote',
  model?: string,
): Promise<{ ok: boolean }> {
  let res: Response
  try {
    res = await fetch(url('/api/tts/test'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ voice, speed, engine, model }),
    })
  } catch {
    signalBackendDown()
    throw new Error('Backend is unreachable (restarting)')
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    const err = new Error(body.detail || `test failed (${res.status})`) as Error & { status?: number }
    err.status = res.status
    throw err
  }
  return res.json()
}

/** Voice + model discovery (#231, #443, #448): the names a remote server
 *  offers via its non-standard GET /voices, plus the model ids from the
 *  standard GET /v1/models. The backend probe NEVER errors—an
 *  unreachable or list-less server resolves to empty lists and the UI
 *  falls back to free-text. Drafts ride in the body so discovery works
 *  before the first Save. */
export async function ttsVoices(
  endpoint?: string,
  apiKey?: string,
  remoteApi?: 'openai' | 'moss',
): Promise<{ voices: string[]; models: string[] }> {
  let res: Response
  try {
    res = await fetch(url('/api/tts/voices'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoint, api_key: apiKey, remote_api: remoteApi }),
    })
  } catch {
    return { voices: [], models: [] } // backend down: free-text fallback
  }
  if (!res.ok) return { voices: [], models: [] } // 409 not-configured included
  const body = (await res.json().catch(() => ({}))) as { voices?: unknown; models?: unknown }
  const strs = (xs: unknown): string[] =>
    Array.isArray(xs) ? xs.filter((v): v is string => typeof v === 'string') : []
  return { voices: strs(body.voices), models: strs(body.models) }
}

/** Fire-and-forget stop handshake: raises the backend's supersede floor to
 *  `floor` (the frontend's current utterance generation), so any in-flight
 *  chunk belonging to an older-or-equal generation aborts at its next
 *  sentence boundary instead of holding the engine. */
export const ttsStop = (floor: number) => {
  if (floor <= 0) return
  fetch(url('/api/tts/stop'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ floor }),
  }).catch(() => {})
}

/** Synthesize one prose chunk; resolves to a WAV blob. 409 = either the
 *  utterance was superseded (body detail "superseded" — benign, drop it) or
 *  the model is missing (offer the Settings download). voice/speed/epoch
 *  override the stored settings (Settings preview); omitted = server default. */
export async function ttsSynthesize(
  text: string,
  signal?: AbortSignal,
  opts?: { voice?: string; speed?: number; epoch?: number },
): Promise<Blob> {
  let res: Response
  try {
    res = await fetch(url('/api/tts/synthesize'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        voice: opts?.voice,
        speed: opts?.speed,
        epoch: opts?.epoch,
      }),
      signal,
    })
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    signalBackendDown()
    throw new Error('Backend is unreachable (restarting)')
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    const err = new Error(body.detail || `synthesis failed (${res.status})`) as Error & {
      status?: number
      superseded?: boolean
      code?: string
    }
    err.status = res.status
    // A superseded 409 is the queue's benign hand-off signal (an utterance
    // was floored away), not a missing-model error — tag it so the store's
    // failure path stays silent instead of flipping `ready` off. A remote
    // not-configured 409 (#205) carries a machine-readable code instead.
    if (res.status === 409 && body.detail === 'superseded') err.superseded = true
    if (res.status === 409 && body.code === 'not-configured') err.code = body.code
    throw err
  }
  return res.blob()
}

/** Download the TTS model; onLine receives each progress JSON line. */
export async function ttsDownload(onLine: (p: { stage: string; received?: number; total?: number; detail?: string }) => void): Promise<void> {
  let res: Response
  try {
    res = await fetch(url('/api/tts/download'), { method: 'POST' })
  } catch {
    signalBackendDown()
    throw new Error('Backend is unreachable (restarting)')
  }
  if (!res.ok || !res.body) {
    const body = await res.json().catch(() => ({}))
    throw new Error(body.detail || `download failed (${res.status})`)
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    let idx: number
    while ((idx = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, idx).trim()
      buf = buf.slice(idx + 1)
      if (line) onLine(JSON.parse(line))
    }
  }
}

export const deleteFile = (workspace: string, path: string) =>
  api<{ ok: boolean }>(
    `/api/files?workspace=${encodeURIComponent(workspace)}&path=${encodeURIComponent(path)}`,
    { method: 'DELETE' },
  )

// ---------------------------------------------------------------- remote hosting

export interface RemoteHostFound {
  name: string
  host: string
  port: number
  protocol: number
  /** Per-process instance id — used to hide this machine itself. */
  iid: string
  /** Stable per-host id — scopes conversations across restarts. */
  hid?: string
  os: string
  /** Host requires a passphrase. */
  auth: boolean
}

export interface RemoteStatus {
  connected: boolean
  url?: string
  name?: string
  host_id?: string
  os?: string
  app_version?: string
  workspace_root?: string
}

export interface RemoteDevice {
  host_id: string
  url: string
  name: string
  os?: string
  status: 'online' | 'offline' | 'cached' | 'error'
  workspaces: WorkspaceRow[]
}

/** mDNS sweep (~2.5s) for YAAH hosts on this LAN. */
export const discoverHosts = () =>
  api<{ hosts: RemoteHostFound[] }>('/api/remote/discover')

/** This instance's own handshake info (instance id, hostname, …). */
export const localInstanceInfo = () =>
  api<{ instance_id: string; hostname: string }>('/api/remote/info')

export const listRemoteDevices = () =>
  api<{ devices: RemoteDevice[] }>('/api/remote/devices')

// ---- LAN thin-client hosting (#988) ----

export interface LanSessionRow {
  id: string
  name: string
  created: number
  last_seen: number
}

export interface LanHostingPublic {
  enabled: boolean
  port: number
  paired_devices: number
  server_running: boolean
  server_port: number | null
  /** Best-effort clickable URL (desktop's LAN IP + port); '' when unknown. */
  url?: string
  /** Whether a dedicated pairing passphrase is stored (never the secret). */
  has_dedicated_passphrase?: boolean
}

export const listLanSessions = () =>
  api<{ devices: LanSessionRow[]; active: number }>('/api/lan/sessions')

export const revokeLanSession = (id: string) =>
  api<{ ok: boolean }>(`/api/lan/sessions/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })

/** Converge the listener onto the stored block (+ best-effort firewall). */
export const applyLanHosting = () =>
  api<LanHostingPublic & { ok: boolean; error?: string }>('/api/lan/apply', { method: 'POST' })

export const getLanStatus = () => api<LanHostingPublic>('/api/lan/status')


export const addRemoteDevice = (url: string, passphrase: string) =>
  api<RemoteDevice>('/api/remote/devices', {
    method: 'POST',
    body: JSON.stringify({ url, passphrase }),
  })

export const connectRemoteDevice = (hostId: string, passphrase: string) =>
  api<RemoteDevice>(`/api/remote/devices/${encodeURIComponent(hostId)}/connect`, {
    method: 'POST',
    body: JSON.stringify({ passphrase }),
  })

export const disconnectRemoteDevice = (hostId: string) =>
  api<{ ok: boolean }>(`/api/remote/devices/${encodeURIComponent(hostId)}/disconnect`, { method: 'POST' })

export const removeRemoteDevice = (hostId: string) =>
  api<{ ok: boolean }>(`/api/remote/devices/${encodeURIComponent(hostId)}`, { method: 'DELETE' })

export interface RemoteConversation {
  host_id: string
  conversation_id: string
  title: string
  workspace: string | null
  updated_at: string
  revision: string
  sync_status: 'synced' | 'pending'
}

export const listRemoteDeviceConversations = (hostId: string) =>
  api<{ conversations: RemoteConversation[]; status: 'online' | 'cached' }>(
    `/api/remote/devices/${encodeURIComponent(hostId)}/conversations`,
  )

export interface RemoteRunning {
  status: 'online' | 'cached'
  /** conversation_ids mid-turn (yellow tracer). */
  running: string[]
  /** conversation_ids parked on a pending ask_user answer (orange bar). */
  pending: string[]
}

export const getRemoteDeviceRunning = (hostId: string) =>
  api<RemoteRunning>(
    `/api/remote/devices/${encodeURIComponent(hostId)}/running`,
  )

export const getRemoteDeviceMessages = (hostId: string, conversationId: string) =>
  api<StoredMessage[]>(
    `/api/remote/devices/${encodeURIComponent(hostId)}/conversations/${encodeURIComponent(conversationId)}/messages`,
  )

/** #1229 review round 5: the owner's retained tape for a remote-owned
 *  turn - the events catch-up + the pending ask_user registration
 *  (the remote twin of getAgentTape; the viewer's recovery source). */
export const getRemoteDeviceTape = (
  hostId: string,
  conversationId: string,
  after = 0,
) =>
  api<{
    running: boolean
    offset: number
    events: AgentTapeEvent[]
    outcome?: AgentTapeEvent | null
    pending_question?: AgentTapePendingQuestion | null
    /** #1229 review round 16: the run's pending approval/plan gate. */
    pending_gate?: AgentTapeGate | null
    epoch?: string
  }>(
    `/api/remote/devices/${encodeURIComponent(hostId)}/tape?conversation_id=${encodeURIComponent(conversationId)}&after=${after}`,
  )

export interface RemoteSnapshot {
  conversation: { id: number; title: string; workspace: string | null }
  messages: StoredMessage[]
  revision: string
}

const remoteChatPath = (hostId: string, conversationId: string) =>
  `/api/remote/devices/${encodeURIComponent(hostId)}/conversations/${encodeURIComponent(conversationId)}`

export const getRemoteDeviceSnapshot = (hostId: string, conversationId: string) =>
  api<RemoteSnapshot>(`${remoteChatPath(hostId, conversationId)}/snapshot`)

export const acquireRemoteDeviceLease = (hostId: string, conversationId: string, revision: string, holderId: string) =>
  api<{ ok: boolean; lease_token: string; expires_at: number; revision: string; lease_seconds: number }>(`${remoteChatPath(hostId, conversationId)}/lease`, {
    method: 'POST', body: JSON.stringify({ revision, holder_id: holderId }),
  })

export const renewRemoteDeviceLease = (hostId: string, conversationId: string, leaseToken: string) =>
  api<{ ok: boolean; lease_token: string; expires_at: number; lease_seconds: number }>(`${remoteChatPath(hostId, conversationId)}/lease`, {
    method: 'POST', body: JSON.stringify({ lease_token: leaseToken }),
  })

export const releaseRemoteDeviceLease = (hostId: string, conversationId: string, leaseToken: string) =>
  api<{ ok: boolean; released: boolean }>(`${remoteChatPath(hostId, conversationId)}/lease`, {
    method: 'DELETE', body: JSON.stringify({ lease_token: leaseToken }),
  })

export const commitRemoteDeviceSnapshot = (hostId: string, conversationId: string, body: {
  lease_token: string; revision: string; commit_id: string
  conversation: RemoteSnapshot['conversation']; messages: StoredMessage[]
}) => api<{ ok: boolean; commit_id: string; revision: string; message_count: number; replayed: boolean }>(
  `${remoteChatPath(hostId, conversationId)}/commit`, { method: 'POST', body: JSON.stringify(body) },
)

export const syncPendingRemoteDeviceCommits = (hostId: string, conversationId: string) =>
  api<{ synced: number; pending: number; conflict?: unknown }>(`${remoteChatPath(hostId, conversationId)}/sync-pending`, { method: 'POST' })

export const remoteStatus = () => api<RemoteStatus>('/api/remote/status')

// ---------------------------------------------------------------- agent stream

export interface AgentEvent {
  type:
    | 'text'
    | 'say'
    | 'user_injected'
    | 'queued_autosend'
    | 'thinking'
    | 'tool_start'
    | 'tool_progress'
    | 'tool_result'
    | 'approval_request'
    | 'approval_decision'
    | 'sub_agent_spawned'
    | 'sub_agent_progress'
    | 'sub_agent_done'
    | 'file_changes'
    | 'model_call'
    | 'title'
    | 'usage'
    | 'done'
    | 'error'
    | 'stopped'
    | 'skill_not_found'
    | 'note'
    | 'goal'
    | 'compaction'
    /** Driver dropped events for a saturated tail (#1222 review). */
    | 'remote_stream_overflow'
    /** Confirmed turn closure marker for a SATURATED tail (#1223
     *  round-3 follow-up): the done/stopped event rode the tap state
     *  because the queue dropped it. Same confirmed-closure meaning
     *  as done/stopped - the stale-card retire fires on it. */
    | 'remote_turn_closed'
  text?: string
  name?: string
  args?: unknown
  result?: unknown
  message?: string
  /** Parent tool call ID; in sub-agent progress this identifies the spawn. */
  call_id?: string
  /** Inner child tool ID, distinct from the parent spawn ID. */
  tool_call_id?: string
  /** Server-measured wall time of the call in ms (#445); omitted on
   *  tool_start and for paths that never executed (malformed args). */
  duration_ms?: number
  /** Namespaced approval gate ID used only to answer access requests. */
  approval_call_id?: string
  /** Spoken briefing for read-aloud (#66) — speech-only, never rendered. */
  say?: string
  /** Soft injection landed (#7): the queued message is now a real turn. */
  id?: number
  /** #1333: the peer-note sender identity when the injection carries a
   *  peer note (rendered as the labeled chip; no local echo exists). */
  peer_note?: { sender_conv_id?: number | null; sender_name?: string }
  /** #1334: the watch identity when the injection carries a run-end
   *  watch notice (rendered as the labeled chip). */
  watch_notice?: { target_conv_id?: number | null;
                   target_name?: string; end_state?: string }
  /** #949: the injection delivered as a hard steer (framed as a
   *  re-prioritization, not a failed action). */
  steered?: boolean
  images?: string[]
  /** Structured text attachments riding the injected message (#142). */
  attachments?: Array<Record<string, unknown>>
  skills?: string[]
  /** Run ended with messages still queued (#7): auto-send them. */
  items?: Array<{ id: number; text: string; skills?: string[]; images?: string[]; attachments?: Array<Record<string, unknown>> }>
  /** Live output chunk while a shell tool runs (tool_progress). */
  chunk?: string
  /** Sub-agent identity (sub_agent_* events). */
  agent_id?: number
  /** Provider + model a pending chat call is waiting on (model_call, #43). */
  provider?: string
  /** Model-generated chat title (title event, issue #60). */
  title?: string
  agent_type?: string
  prompt?: string
  status?: string
  turns?: number
  note?: string
  /** Inner event type wrapped by sub_agent_progress. */
  kind?: string
  /** #844 goal+verification: 'verification_failed' (verifier rejected a
   *  natural completion) or 'iteration' (a re-run was steered by nextAction). */
  phase?: 'verification_failed' | 'iteration'
  /** #844: the post-turn completion verifier's pass/fail verdict. */
  passed?: boolean
  /** #844: the verifier's explanation for its verdict. */
  reason?: string
  /** #844: the verifier's steer for the next iteration. */
  nextAction?: string
  /** Exact context size (usage.prompt_tokens) of the turn's final model call. */
  usage_tokens?: number
  /** Turn's accumulated billed cost so far (#627). Old frontends only. */
  turn_cost?: number
  /** Session cumulative billed cost (#1245) — the DB total at this tick,
   *  matching what the context endpoint reports. Preferred over turn_cost. */
  cost_spent?: number
  /** Net workspace changes made during this run. */
  files?: Array<{ path: string; added: number; deleted: number; binary?: boolean }>
  added?: number
  deleted?: number
  /** #1362: other conversations that wrote a file this run changed while
   *  their run was still in flight (the journal's live-writer signal).
   *  `title` is the chat's title when its row still exists, else null. */
  collisions?: { conversation_id: number; title?: string | null }[]
  model?: string
  error?: string
  /** Context window the fold's prompt_tokens are measured against
   *  (compaction event, #1213). */
  context_window?: number | null
  /** Measured prompt size at the fold (compaction event, #1213). */
  prompt_tokens?: number
  /** Compaction phase: pre_request / mid_turn / reactive (#1213). The
   *  wire field is `phase` (shared with the goal event's union member);
   *  the compaction branch reads `(ev as { phase?: string }).phase`. */
  fold_phase?: string
}

/**
 * POST one turn to the agent endpoint (#1203, ADR-0036): the endpoint
 * answers immediately ("run started") and every event arrives on the
 * hub WebSocket - there is no response stream to read any more. The
 * caller subscribes to the hub BEFORE posting and follows the run to
 * its terminal event.
 *
 * Throws on a non-OK response (409 busy / 503 shutdown) - the caller
 * rolls its optimistic rows back. The signal is kept for the caller's
 * own bookkeeping; an abort no longer cancels the run (the run is
 * server-owned - the cancel endpoint is the only stop channel).
 */
export async function postAgentTurn(
  conversationId: number,
  message: string,
  workspace: string,
  signal?: AbortSignal,
  images: string[] = [],
  skills: string[] = [],
  resume = false,
  /** Structured text attachments (#142): travel as data alongside the
   *  message; the model context is rebuilt server-side. */
  attachments: Array<Record<string, unknown>> = [],
): Promise<void> {
  let res: Response
  try {
    res = await fetch(url(`/api/agent/${conversationId}`), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, workspace, images, skills, resume, attachments }),
      signal,
    })
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    signalBackendDown()
    throw e
  }
  if (!res.ok) {
    throw new Error(`Agent error ${res.status}: ${await res.text()}`)
  }
}

/** #1229 review round 6: accept the server-held queued_autosend custody
 *  record - the client has taken the handoff (live frame or tape
 *  catch-up) and the record must not re-fire the prompts. Best-effort:
 *  a failed clear leaves the record for the next claim to supersede. */
export const postAgentHandoffAccept = (
  conversationId: number,
  // #1229 review round 16: when the batch is known (snapshot
  // recovery), the accept is BATCH-MATCHED - the server clears its
  // custody record only when it still holds exactly these items, so
  // a stale accept can never erase a successor run's record. No
  // batch (the live-frame path) keeps the blanket accept.
  items?: Array<{ id: number; text: string; skills?: string[]; images?: string[] }>,
) =>
  api<{ ok: boolean }>(
    // #1229 review round 8: the route is SINGULAR (`/api/agent/...`,
    // main.py's handoff-accept) - the plural `/api/agents/...` prefix
    // 404s and silently lost every accept.
    items && items.length > 0
      ? `/api/agent/${conversationId}/handoff-accept-batch`
      : `/api/agent/${conversationId}/handoff-accept`,
    {
      method: 'POST',
      ...(items && items.length > 0 ? { body: JSON.stringify({ items }) } : {}),
    },
  )

