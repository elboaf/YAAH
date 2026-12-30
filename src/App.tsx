import React, { lazy, Suspense, useEffect, useState } from 'react'
import { BASE, IS_TAURI, getConfig, getConversation, getMessages } from './api'
import { IS_LAN_PAGE, LanConnectedBadge, LanPairGate, assertPaired } from './lanPairGate'
import { quantizeUiScale } from './jitter'
import { AgentChatLiveFollow, AgentRunWatcher, ChatPanel, ImageLightbox, PreviewModal, RemoteRunWatcher, RunHubMirror, Sidebar, ToastStack, useModelList } from './components'
// #1111 item 4: Settings is a lazy chunk - the ~2500-line Settings surface
// leaves the initial bundle. The import() below is what splits it; the idle
// prefetch warms the chunk so opening Settings costs no network round-trip.
const SettingsView = lazy(() => import('./SettingsView').then((m) => ({ default: m.SettingsView })))
const BoardView = lazy(() => import('./components/BoardView').then((m) => ({ default: m.BoardView })))
import { NativeMenuGate } from './nativeMenu'
import { useAgent, persistConversationId } from './store'
import { NotificationSounds } from './NotificationSounds'
import { hubForceReconcile } from './runHub'

/* #1111 review round: a rejected lazy-chunk import escapes Suspense and
   reaches the ROOT ErrorBoundary in main.tsx, whose fallback replaces the
   whole app with a reload screen. This Settings-scoped boundary contains
   the failure to the Settings surface. It also catches a Settings render
   throw — same containment, same trade.

   The failure UI renders HERE, inside the boundary — it cannot live in the
   parent. On failure the boundary re-renders its parent's children, and the
   lazy element in that subtree still carries the rejected payload: React
   re-throws while rendering those children, a re-thrown error from inside a
   boundary's own children bypasses it, and the ROOT ErrorBoundary takes the
   app down anyway. So the recovery screen must be the boundary's own
   output.

   The failure branch keys on the lazy component's identity: while the
   import is pending the pending element is on screen, so the boundary must
   NOT flip to the failure screen yet — it flips on the re-render after the
   rejection is cached. React caches the rejected payload for the page
   session, so no "back" can restore Settings — but the cached rejection
   does NOT prevent rendering ChatPanel: a Back to chat action flips the
   parent's page state, which unmounts this whole boundary (it wraps only
   the Settings branch) and returns to chat. Reload stays for retrying
   Settings in a fresh page session. */
class SettingsChunkBoundary extends React.Component<
  { children: React.ReactNode; onBackToChat: () => void },
  { failed: boolean }
> {
  state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  componentDidCatch(error: Error) {
    console.error('[SettingsChunkBoundary]', error)
  }
  render() {
    if (this.state.failed) {
      return (
        <div className="flex flex-1 flex-col items-center justify-center gap-3">
          <p className="text-xs text-red-400" role="alert">
            Settings failed to load — reload the app to try Settings again.
          </p>
          <div className="flex gap-2">
            <button
              className="rounded bg-zinc-700 px-3 py-1.5 text-xs text-zinc-200 hover:bg-zinc-600"
              onClick={this.props.onBackToChat}
            >
              Back to chat
            </button>
            <button
              className="rounded bg-orange-600 px-3 py-1.5 text-xs text-white hover:bg-orange-500"
              onClick={() => window.location.reload()}
            >
              Reload
            </button>
          </div>
        </div>
      )
    }
    return this.props.children
  }
}

/**
 * Board-scoped boundary (#1462 review): same containment shape as
 * SettingsChunkBoundary - a rejected BoardView import is contained to the
 * board branch instead of reaching the root ErrorBoundary (which replaces
 * the whole app with Reload-only). The failure screen's Back to chat
 * closes the board; Reload stays for a fresh page session.
 */
class BoardChunkBoundary extends React.Component<
  { children: React.ReactNode; onBackToChat: () => void },
  { failed: boolean }
> {
  state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  componentDidCatch(error: Error) {
    console.error('[BoardChunkBoundary]', error)
  }
  render() {
    if (this.state.failed) {
      return (
        <div className="flex flex-1 flex-col items-center justify-center gap-3">
          <p className="text-xs text-red-400" role="alert">
            Board failed to load — reload the app to try the board again.
          </p>
          <div className="flex gap-2">
            <button
              className="rounded bg-zinc-700 px-3 py-1.5 text-xs text-zinc-200 hover:bg-zinc-600"
              onClick={this.props.onBackToChat}
            >
              Back to chat
            </button>
            <button
              className="rounded bg-orange-600 px-3 py-1.5 text-xs text-white hover:bg-orange-500"
              onClick={() => window.location.reload()}
            >
              Reload
            </button>
          </div>
        </div>
      )
    }
    return this.props.children
  }
}

/**
 * Recovery banner: when any API call finds the backend unreachable, poll
 * /api/health until it answers again, then reload so every panel refetches
 * clean state. The banner never restarts the backend on its own (issue
 * #254): a cold PyInstaller start or a loaded VM can legitimately stay
 * silent past any fixed threshold, and auto-killing murdered healthy,
 * still-starting backends in a restart ping-pong. The kill is manual —
 * a "Restart backend" button (Tauri only) for hangs and the parked
 * crash-loop state — and a count-up timer shows how long it's been dark.
 */
export function BackendRecoveryBanner() {
  // How often to poll /api/health while it's down. 8s: responsive enough
  // for the timer, cheap enough to never matter.
  const POLL_INTERVAL_MS = 8000
  const [down, setDown] = useState(false)
  const [downMs, setDownMs] = useState(0)
  const [restarting, setRestarting] = useState(false)
  useEffect(() => {
    let poll: number | undefined
    let tick: number | undefined
    let firstFailure = 0
    const check = async () => {
      try {
        // Abort after one poll interval: a fetch that hangs forever (rather
        // than failing fast) would otherwise stall this check loop and mask
        // the downtime the timer is meant to show.
        const res = await fetch(`${BASE}/api/health`, {
          cache: 'no-store',
          signal: AbortSignal.timeout(POLL_INTERVAL_MS),
        })
        if (res.ok) {
          // Backend is back: reload so all panels refetch fresh state.
          window.location.reload()
          return
        }
        throw new Error(String(res.status))
      } catch {
        // Down. Record the first failure time; the timer reads it. No kill
        // here — see the component docstring (#254): the user decides.
        if (firstFailure === 0) {
          firstFailure = Date.now()
          setDownMs(0)
        } else {
          setDownMs(Date.now() - firstFailure)
        }
      }
    }
    const start = () => {
      if (poll !== undefined) return
      setDown(true)
      setRestarting(false)
      firstFailure = 0
      poll = window.setInterval(check, POLL_INTERVAL_MS)
      // Cheap 1s tick keeps the count-up timer moving between polls.
      tick = window.setInterval(() => {
        if (firstFailure !== 0) setDownMs(Date.now() - firstFailure)
      }, 1000)
      void check()
    }
    const onDown = () => start()
    const onStatus = (e: Event) => {
      const detail = (e as CustomEvent<{ status?: string }>).detail
      // 'down' = process exited (supervisor handles respawn); 'error' =
      // startup failure or parked crash-loop — the banner watches either.
      if (detail?.status === 'down' || detail?.status === 'error') start()
    }
    window.addEventListener('backend-down', onDown)
    window.addEventListener('backend-status', onStatus)
    return () => {
      window.removeEventListener('backend-down', onDown)
      window.removeEventListener('backend-status', onStatus)
      if (poll !== undefined) window.clearInterval(poll)
      if (tick !== undefined) window.clearInterval(tick)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  const restart = () => {
    if (!IS_TAURI) return
    setRestarting(true)
    import('@tauri-apps/api/core')
      .then(({ invoke }) => invoke('restart_backend'))
      .catch(() => {})
  }
  if (!down) return null
  return (
    <div className="absolute inset-x-0 top-0 z-50 bg-red-950/90 px-4 py-1.5 text-center text-sm text-red-200">
      Backend is unreachable — {Math.round(downMs / 1000)} s{' '}
      {restarting ? '— restarting it' : '— waiting for it to come back'} …{' '}
      {IS_TAURI && (
        <button
          type="button"
          onClick={restart}
          className="ml-2 rounded border border-red-400/50 px-2 py-0.5 text-xs font-semibold text-red-100 hover:bg-red-800/70 focus:outline-none focus:ring-2 focus:ring-red-500"
        >
          Restart backend
        </button>
      )}
    </div>
  )
}

/**
 * Interface scale: applies the persisted `ui_scale` config value as CSS zoom
 * on the app root and re-applies it live when Settings saves a new one.
 * Zoom keeps the terminal-grade density identity intact at 1.0 while letting
 * the user choose a larger, crisper reading size (100–150%). Layout is
 * computed in device pixels, so panes reflow instead of clipping.
 */function UiScale() {
  useEffect(() => {
    const apply = (scale: number) => {
      // Issue #133: quantize before it touches the DOM — a fractional zoom
      // (hand-edited config, fp drift from a stored value) makes WebView2
      // round device pixels differently frame-to-frame, reading as a ~1px
      // dance of the whole client area inside a still window frame.
      // Garbage (NaN/0/negative) quantizes back to 1.0.
      const q = quantizeUiScale(Number(scale) || 1.0)
      // Inline styles only: WebView2's legacy zoom rejects var() in
      // stylesheets, but honors element.style.zoom. Zoom on #root with a
      // full-size box lands exactly on the visual viewport — no box
      // compensation wanted (zoom scales laid-out content, not the box's
      // own percentage-resolved size). Viewport units inside the zoomed
      // subtree get zoomed a second time, so overlays use percentages.
      const rootEl = document.getElementById('root')
      if (!rootEl) return
      rootEl.style.zoom = String(q)
    }
    // Restore the persisted scale (backend config; blank = 1.0 default).
    getConfig()
      .then((c) => apply(Number(c.ui_scale) || 1.0))
      .catch(() => {})
    // Settings saved: apply immediately, no reload needed.
    const onChange = (e: Event) =>
      apply(Number((e as CustomEvent<{ scale?: number }>).detail?.scale) || 1.0)
    window.addEventListener('ui-scale-changed', onChange)
    return () => window.removeEventListener('ui-scale-changed', onChange)
  }, [])
  return null
}

/**
 * Access mode: loads the persisted `access_mode` config value into the store
 * at startup and follows live changes (plan-mode exit, other windows, the
 * paired LAN browser) via a window event, mirroring the ui-scale pattern.
 *
 * #1101 (ADR-0033): the event is window-local, so it never crosses machines
 * — a save from a paired phone left other clients' chips showing the old
 * mode while the backend tool gate already read the new one (it re-reads
 * config per call). The chip is backend truth, so this component also
 * re-reads /api/config on visibility/focus changes and on a slow interval
 * (60s), same shape as SayInChatSync's providers-changed re-apply. A
 * window that just saved its own mode still wins between refetches: the
 * local save already wrote the same value the refetch returns.
 */
export function AccessModeSync() {
  useEffect(() => {
    const apply = () => {
      getConfig()
        .then((c) => {
          const m = c.access_mode
          if (m === 'ask' || m === 'plan' || m === 'full') {
            useAgent.getState().setAccessMode(m)
          }
        })
        .catch(() => {})
    }
    apply()
    const onChange = (e: Event) => {
      const mode = (e as CustomEvent<{ mode?: string }>).detail?.mode
      if (mode === 'ask' || mode === 'plan' || mode === 'full') {
        useAgent.getState().setAccessMode(mode)
      }
    }
    window.addEventListener('yaah-access-mode-changed', onChange)
    document.addEventListener('visibilitychange', apply)
    window.addEventListener('focus', apply)
    // #1101 round 2: while ANY chat is open its tape poll (500 ms) carries
    // this client's shown mode and picks up `pendingMode`; that is the
    // fast path. The 2 s re-read below is the path for a desktop with no
    // chat open - the review's regression shape: a phone saves `full`
    // while the desktop stays focused and idle. The 60 s interval remains
    // as the last-resort backstop.
    const fast = window.setInterval(apply, 2_000)
    const poll = window.setInterval(apply, 60_000)
    return () => {
      window.removeEventListener('yaah-access-mode-changed', onChange)
      document.removeEventListener('visibilitychange', apply)
      window.removeEventListener('focus', apply)
      window.clearInterval(fast)
      window.clearInterval(poll)
    }
  }, [])
  return null
}

/**
 * #1204 (ADR-0036): the wake/reattach trigger. The hub's reconcile hook
 * fires when the socket's onclose fired and it reopened - but a
 * suspended webview (mobile sleep, a backgrounded tab frozen by the OS)
 * often keeps the socket "open" from the JS side: no close, no
 * reconnect, no reconcile, and a stale view on wake. On visibility/focus
 * regain this re-runs the SAME reconcilers the drop-reconnect path uses
 * (hubForceReconcile → RunHubMirror.startReconcile), so the open
 * conversation reattaches to backend truth - tape catch-up for a live
 * run, terminal state for an ended one - with no choice dialog anywhere.
 * Harmless when idle (no reconcilers registered → no-op). Hidden→visible
 * only: a hide never fires it, and the guard skips a visibilitychange
 * whose document is still hidden.
 */
export function RunReattachSync() {
  useEffect(() => {
    const onVisible = () => {
      // Guard: visibilitychange can fire for OTHER reasons (a prerender,
      // an emulation) - reconcile only when the document actually became
      // visible.
      if (document.visibilityState !== 'visible') return
      hubForceReconcile()
    }
    const onFocus = () => hubForceReconcile()
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('focus', onFocus)
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('focus', onFocus)
    }
  }, [])
  return null
}

/**
 * #207: hydrate the "show <say> emissions in chat" flag from the saved
 * voice config at startup, and follow live changes (Settings saved in this
 * or another window) via the providers-changed event — the same shape as
 * AccessMode above.
 */
function SayInChatSync() {
  useEffect(() => {
    const apply = () => {
      getConfig()
        .then((c) => {
          useAgent.getState().setSayInChat(c.voice?.say_in_chat === true)
        })
        .catch(() => {})
    }
    apply()
    window.addEventListener('providers-changed', apply)
    return () => window.removeEventListener('providers-changed', apply)
  }, [])
  return null
}

/**
 * Session restore: the recovery banner reloads the whole app when the backend
 * comes back, and a plain F5 does too. Without this, a reload silently lands
 * on a fresh "draft" — the next send then creates a brand-new conversation,
 * which looks like the app switched chats on its own. Mirrors the workspace
 * restore pattern: localStorage id → reopen + load history (async), and if
 * the conversation no longer exists, just clear the stale id.
 */
function RestoreSession() {
  useEffect(() => {
    let stored: string | null = null
    try {
      stored = localStorage.getItem('agent.conversationId')
    } catch {
      stored = null
    }
    const id = stored ? Number(stored) : NaN
    if (!Number.isInteger(id) || id <= 0) return
    getMessages(id)
      .then((rows) => {
        useAgent.getState().setConversationId(id)
        // #1217: best-effort fold metadata for the marker rebuild - a
        // failure degrades to today's no-marker behavior, never blocks.
        getConversation(id)
          .then((conv) =>
            useAgent.getState().loadHistory(id, rows, {
              compaction: { watermark: conv.compaction_watermark, summary: conv.compaction_summary },
            }),
          )
          .catch(() => useAgent.getState().loadHistory(id, rows))
      })
      .catch(() => persistConversationId(null))
  }, [])
  return null
}

/**
 * #988 phone usability (minimal pass): small-screen navigation chrome.
 * A hamburger toggles the sidebar drawer (the CSS in index.css does the
 * overlay below lg); a scrim click closes it. Renders nothing on
 * desktop-sized windows - the desktop layout is untouched.
 */
function SmallScreenNav() {
  const toggle = () => document.body.classList.toggle('yaah-sidebar-open')
  const close = () => document.body.classList.remove('yaah-sidebar-open')
  useEffect(() => {
    window.addEventListener('yaah-sidebar-toggle', toggle)
    window.addEventListener('yaah-sidebar-close', close)
    return () => {
      window.removeEventListener('yaah-sidebar-toggle', toggle)
      window.removeEventListener('yaah-sidebar-close', close)
      document.body.classList.remove('yaah-sidebar-open')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  return (
    <>
      <button
        type="button"
        aria-label="Open navigation"
        className="yaah-sidebar-toggle fixed left-2 top-2 z-50 items-center rounded bg-zinc-800/90 px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-700"
        onClick={toggle}
      >
        &#9776;
      </button>
      <div className="yaah-sidebar-scrim" onClick={close} data-testid="sidebar-scrim" />
    </>
  )
}

export default function LanPairScreen() {
  const [lanState, setLanState] = useState<'checking' | 'paired' | 'gate' | 'error'>(
    IS_LAN_PAGE ? 'checking' : 'paired',
  )
  const probe = () => {
    void assertPaired().then((state) => {
      setLanState(state === 'paired' ? 'paired' : state === 'error' ? 'error' : 'gate')
    })
  }
  useEffect(() => {
    if (!IS_LAN_PAGE) return
    probe()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  if (lanState === 'checking') {
    return (
      <div className="flex h-full w-full items-center justify-center bg-[#1e1e1e] text-sm text-zinc-500">
        connecting...
      </div>
    )
  }
  if (lanState === 'error') {
    // M12: a 503 or a dropped connection must NOT show the passphrase
    // gate - a paired device would look unpaired. Retry keeps the token.
    return (
      <div className="flex h-full w-full flex-col items-center justify-center gap-3 bg-[#1e1e1e] text-sm text-zinc-400">
        <span>Cannot reach the desktop right now.</span>
        <button
          type="button"
          onClick={probe}
          className="rounded bg-zinc-700 px-3 py-1.5 text-xs text-zinc-100 hover:bg-zinc-600"
        >
          Retry
        </button>
      </div>
    )
  }
  if (lanState === 'gate') {
    return <LanPairGate onPaired={() => setLanState('paired')} />
  }
  return <MainApp />
}

/** The gated application UI. All hooks live HERE, so a LAN page's initial
 *  render (checking/gate/error) never skips a hook of the real app
 *  (M13 review): the parent only early-returns between complete components. */
function MainApp() {
  // The gated application UI (M13): every hook lives here, and this
  // component mounts only after the LAN pairing state is settled.
  // #896: the Sidebar's Settings button dispatches `settings-opened`; App
  // owns the page swap (ChatPanel ↔ SettingsView) since the #889 refactor.
  // A listener here was never added, so the button set a dead local and
  // nothing opened — this is what re-opens the page.
  const [showSettings, setShowSettings] = useState(false)
  // #1462: the board ticker dispatches `board-opened`; App owns the page
  // swap (ChatPanel <-> BoardView) exactly like Settings does. The board
  // is a lazy chunk too - it rides the same Suspense shape.
  const [showBoard, setShowBoard] = useState(false)
  const boardWorkspace = useAgent((s) => s.workspace)
  const { refresh: refreshModels } = useModelList()
  // #1462 review: the two page swaps are mutually exclusive - opening one
  // clears the other, so closing a page always returns to chat (an
  // uncleared flag made Settings open behind the board, then reveal
  // itself when the board closed).
  useEffect(() => {
    const open = () => {
      setShowBoard(false)
      setShowSettings(true)
    }
    window.addEventListener('settings-opened', open)
    return () => window.removeEventListener('settings-opened', open)
  }, [])
  useEffect(() => {
    const open = () => {
      setShowSettings(false)
      setShowBoard(true)
    }
    window.addEventListener('board-opened', open)
    return () => window.removeEventListener('board-opened', open)
  }, [])
  return (
    <div className="relative flex h-full w-full bg-[#1e1e1e] text-[#d4d4d4] font-sans">
      {/* #287: suppress the WebView2 default context menu outside editables
          and images — Back/Refresh/Save as/Print is browser chrome, not Yaah
          UI. Mount-first so the capture listener registers before anything
          else cares. */}
      <NativeMenuGate />
      <UiScale />
      <AccessModeSync />
      <SayInChatSync />
      {/* #1204: wake/focus → hub reconcile (the suspended-webview reattach
          the socket's onclose path can never see). */}
      <RunReattachSync />
      <BackendRecoveryBanner />
      <RestoreSession />
      <NotificationSounds />
      {/* Scheduled agents (issue #41): poller (toasts + store map) + toast stack */}
      <AgentRunWatcher />
      {/* #457: backend-truth run-state parity for remote-device sidebar rows. */}
      <RemoteRunWatcher />
      <AgentChatLiveFollow />
      <RunHubMirror />
      {/* #1139: the #296 fire-speech watcher is removed — fires never speak. */}
      <Sidebar />
      {/* FilesPanel is GUI-removed (see DESIGN.md Layout): the component and
          its wiring stay in components.tsx — restore by re-adding the mount:
          <FilesPanel /> */}
      {/* #988: "connected to <desktop>" chip, LAN pages only; a no-op on desktop. */}
      <LanConnectedBadge />
      <SmallScreenNav />
      {showBoard ? (
        /* #1462: the board column swap - same lazy-chunk shape as the
           Settings branch. #1462 review: the boundary now exists (the
           comment claimed the containment; the code lacked it) - a
           rejected import is contained to the board branch. */
        <BoardChunkBoundary onBackToChat={() => setShowBoard(false)}>
        <Suspense
          fallback={
            <div className="flex flex-1 flex-col items-center justify-center gap-3">
              <p className="text-xs text-zinc-400" role="status">
                Loading board…
              </p>
              <button
                className="rounded bg-zinc-700 px-3 py-1.5 text-xs text-zinc-200 hover:bg-zinc-600"
                onClick={() => setShowBoard(false)}
              >
                Back to chat
              </button>
            </div>
          }
        >
          {/* #1462 review: keyed by workspace - a workspace switch gets a
              fresh component lifetime, so the previous workspace's
              entries and draft never cross into the new board (and a
              retained draft cannot post to the wrong board). */}
          <BoardView
            key={boardWorkspace ?? ''}
            workspace={boardWorkspace ?? ''}
            onClose={() => setShowBoard(false)}
          />
        </Suspense>
        </BoardChunkBoundary>
      ) : showSettings ? (
        /* The boundary wraps ONLY the Settings branch: a rejected lazy
           import is contained to the Settings surface, and its failure
           screen's Back to chat unmounts the failed boundary itself. */
        <SettingsChunkBoundary onBackToChat={() => setShowSettings(false)}>
        <Suspense
          fallback={
            /* #1111 review round: the old null fallback blanked the whole
               main pane with no way out while the chunk loaded. Status plus
               a Back to chat button that returns immediately — no import
               resolution needed. */
            <div className="flex flex-1 flex-col items-center justify-center gap-3">
              <p className="text-xs text-zinc-400" role="status">
                Loading Settings…
              </p>
              <button
                className="rounded bg-zinc-700 px-3 py-1.5 text-xs text-zinc-200 hover:bg-zinc-600"
                onClick={() => setShowSettings(false)}
              >
                Back to chat
              </button>
            </div>
          }
        >
          <SettingsView
            onClose={() => {
              setShowSettings(false)
              // The old SettingsModal close ran this; keep it — a fresh probe
              // after config edits, bypassing TTL (#685 strip comment).
              void useAgent.getState().refreshGlobals()
              refreshModels()
            }}
          />
        </Suspense>
        </SettingsChunkBoundary>
      ) : (
        <ChatPanel />
      )}
      <PreviewModal />
      <ImageLightbox />
      <ToastStack />
    </div>
  )
}
